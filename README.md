# AutoSocial

English | [简体中文](README.zh-CN.md)

AutoSocial is a small self-hosted web app for scheduling social media posts from a local media folder. It is written in Python (FastAPI, APScheduler, SQLite) and runs in Docker, for example on a NAS or a Linux server.

It was built for one person's own use and is shared as-is. The web UI is available in English (default) and Simplified Chinese, and more languages can be added (see *Languages*).

## What it does

- **Publishes through Buffer** (GraphQL API) to the X, Threads, Instagram, Facebook Pages, LinkedIn, and TikTok channels connected to your Buffer organizations. Supports text, images, and video. Multiple Buffer organizations can be added.
- **Publishes to Bluesky** directly over the AT Protocol, using an App Password. Links and hashtags are turned into facets, large images are compressed, videos are uploaded through `video.bsky.app`, and posts can carry adult/sensitive self-labels.
- **Sends media to Telegram** channels or chats through a bot you create.
- **Watches media folders** on a schedule:
  - Scans folders recursively and skips `@eaDir`, `#recycle`, and hidden files.
  - Remembers each file's SHA-256 hash so a file is not posted to the same account twice.
  - Skips videos longer than 140 seconds (checked with `ffprobe`).
  - Runs at an interval (minutes to months) inside an active time window, which may cross midnight (e.g. `20:00~01:00`), or at fixed times of day.
- **Manages captions**: random pick from several captions separated by `---`, a caption library with categories, a cooldown before a caption is reused (default 7 days), and edit history.
- **Optional AI helpers**: draft captions and suggest a posting plan from past results, using your own OpenAI or Google Gemini API key.
- **Queue, history, and basic analytics**: pending queue, searchable post history, engagement numbers synced from the platforms, and a list of the best-performing media that can be queued again.
- **Publishing calendar**: a week or month view of every account's scheduled posts, using the same filters as the queue.
- **AI Tools menu**: smart scheduling (media scored from past results, a daily post cap, and spacing between posts), caption generation, and the AI settings, all in one menu.
- **Queue editing**: change the time and text of pending or failed posts, reschedule the filtered posts at a fixed interval, and pause automatic sending for one account. Manual "Send now" still works while paused.
- **Safer sending**: if a send times out, the connection drops, or the server restarts mid-send, the post is marked "To verify" and checked against Buffer. It is resent only if Buffer does not have it, so a post is not published twice.
- **Telegram alerts**: a message when a post fails for good, a Buffer channel disconnects, or a watch rule is running low on material. Each alert is sent once.
- **Users**: a built-in admin account plus operator and viewer users with per-page permissions, using HTTP Basic Auth.
- **Media relay for Buffer**: Buffer needs a public URL to fetch media, so each media post gets a random link under `/public-media/{token}` that expires after 48 hours. Every other route requires a login.

## Limitations

- Only one container instance per data folder (SQLite).
- Buffer media posts need a public HTTPS address for `/public-media/*`, for example through Cloudflare Tunnel.
- Analytics depend on what Buffer and Bluesky return and may be incomplete.
- There is no automated test suite yet.

## Requirements

- Docker and Docker Compose v2
- A folder with your images and videos that the container can read
- At least one publishing target:
  - **Buffer**: a Buffer account and API key (Buffer → Settings → API). Media posts also need a public HTTPS URL for this app (see *Media relay* below).
  - **Bluesky**: a handle and an [App Password](https://bsky.app/settings/app-passwords).
  - **Telegram**: a bot token from `@BotFather`, with the bot added to your channel or chat.
- Optional: an OpenAI or Gemini API key for the AI features.

## Quick start

```bash
git clone https://github.com/MbNny/autosocial.git
cd autosocial
cp docker-compose.example.yml docker-compose.yml
cp .env.example .env
# edit .env: set AUTOSOCIAL_ADMIN_PASSWORD and AUTOSOCIAL_TZ
# optional: set AUTOSOCIAL_MEDIA_PATH in .env to an existing media folder
mkdir -p media
docker compose up -d --build
```

Open `http://127.0.0.1:8090`, sign in as `admin` with the password from `.env`, then add your Buffer API key, Bluesky account, or Telegram bot under **Settings**.

## Configuration

Settings are environment variables. Put them in `.env`, which Compose reads automatically.

| Variable | Required | Default | Purpose |
|---|---|---|---|
| `AUTOSOCIAL_ADMIN_PASSWORD` | **yes** | – | Password of the built-in admin account. If it is empty and no users exist, admin routes return 503. It can be changed later in the UI. |
| `AUTOSOCIAL_ADMIN_USER` | no | `admin` | Username of the built-in admin account. |
| `AUTOSOCIAL_LANG` | no | `en` | Default UI language: `en` or `zh-CN`. Each browser can switch with the language menu at the bottom of the sidebar. |
| `AUTOSOCIAL_TZ` | no | `TZ`, then `UTC` | IANA timezone (e.g. `America/New_York`, `Asia/Tokyo`) for schedules, active windows, and the UI clock. |
| `AUTOSOCIAL_DATA_DIR` | no | `/app/data` | Database, settings, thumbnails, and backups. Mount it as a volume. |
| `AUTOSOCIAL_MEDIA_PATH` | no | `./media` | Host folder mounted as the media library by Compose. |
| `AUTOSOCIAL_PORT` | no | `8090` | Local dashboard port published by Compose. |
| `AUTOSOCIAL_MEDIA_DIR` | no | `/app/nas_root` | Root of your media library inside the container. |
| `OPENAI_API_KEY` | no | – | Default AI key if none is saved in the UI. |
| `XBOT_AI_MODEL` | no | – | Default AI model name if none is saved in the UI. |
| `CLOUDFLARED_TOKEN` | only with tunnel | – | Cloudflare Tunnel token for the optional `cloudflared` service. |

API keys entered in the UI (Buffer, Bluesky, Telegram, AI) are stored in the data folder, not in the image.

## Languages

The UI is written in Simplified Chinese and translated at runtime from files in the `i18n/` folder. `i18n/en.json` holds English.

- **Default language**: set `AUTOSOCIAL_LANG` (`en` or `zh-CN`). If it is not set, English is used.
- **Per browser**: pick a language in the menu at the bottom of the sidebar. The choice is saved in a cookie, so different users can use different languages. Opening `/?lang=zh-CN` does the same.
- **API error messages** follow the same choice. Text the app saved earlier (rule notes, send errors) and the built-in queue group names stay in the language they were written in.

To add a language, copy `i18n/en.json` to `i18n/<code>.json` (for example `i18n/ja.json`), set `_meta.name`, and translate the values. The keys are the original Chinese strings, so do not change them. Keep quotes, backticks, `<`, `>`, `$`, braces and backslashes out of the `ui` values. Rebuild the image, and the new language appears in the menu.

## Hosting without a NAS

AutoSocial runs anywhere Docker runs. Whichever option you choose, set `AUTOSOCIAL_ADMIN_PASSWORD`, and keep the data folder (`AUTOSOCIAL_DATA_DIR`) and your media folder (`AUTOSOCIAL_MEDIA_DIR`) on persistent storage, otherwise the database and the list of already-posted files are lost when the container is replaced.

| Option | Cost | Notes |
|---|---|---|
| **VPS** (recommended) — Hetzner, DigitalOcean, Vultr, Linode (Akamai), AWS Lightsail | about 4–6 USD per month for a small instance | Install Docker and Docker Compose, upload your media to a folder on the server, point the media volume in `docker-compose.yml` at it, then `docker compose up -d --build`. Do not expose port 8090 over plain HTTP: put it behind a reverse proxy with HTTPS, or reach it through a VPN or SSH tunnel. |
| **Oracle Cloud Always Free** (ARM instance) | free | Works like a VPS. Getting an account and free ARM capacity approved can be difficult. |
| **Fly.io, Railway, Render** | usage-based, may cost extra | You need a persistent volume for both the data and the media folders, and volumes or always-on instances may be paid add-ons. Run a single instance only (SQLite). |
| **Old PC or Raspberry Pi** with Cloudflare Tunnel | electricity only | Same setup as a NAS. The machine has to stay on for posts to go out. Use the tunnel only for `/public-media/*` (see below). |

## Media relay for Buffer (optional)

Buffer downloads media from a public URL, so media posts through Buffer need HTTPS access to `/public-media/*`. One way to do this is Cloudflare Tunnel:

1. In Cloudflare Zero Trust, create a tunnel and a public hostname (e.g. `media.example.com`) that points to `http://media-relay:8080`.
2. The included relay serves only GET and HEAD requests for validly formatted public media paths. Verify that the public hostname returns 404 for `/` and `/api/accounts`.
3. Put the tunnel token in `.env` as `CLOUDFLARED_TOKEN` and start with `docker compose --profile media-tunnel up -d`.
4. In the UI, set the Buffer **Public media domain** to `https://media.example.com`.

Text-only Buffer posts, Bluesky, and Telegram do not need the relay.

## Data, backups, and upgrades

- All data is in `./data` (`xbot.db`, settings, thumbnails, backups). Back up this folder.
- The app writes a daily SQLite backup to `data/backups` and keeps the latest 14. You can also start a backup in **Settings**.
- To upgrade: `git pull && docker compose up -d --build`. Database changes are applied automatically on start.

## Security notes

- Set a strong `AUTOSOCIAL_ADMIN_PASSWORD`. Basic Auth sends the password with every request, so use HTTPS or keep the UI on your LAN or VPN.
- Do not commit `docker-compose.yml`, `.env`, or `data/`.
- Only expose `/public-media/*` to the internet (see above).
- Automated posting is subject to each platform's terms of service. Check them before use.

## License

[MIT](LICENSE)
