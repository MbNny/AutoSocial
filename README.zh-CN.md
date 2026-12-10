# AutoSocial

[English](README.md) | 简体中文

AutoSocial 是一个可自行部署的小型 Web 应用，用来从本地素材文件夹定时发布社交媒体内容。它用 Python（FastAPI、APScheduler、SQLite）编写，通过 Docker 运行，可以部署在 NAS 或 Linux 服务器上。

这个项目最初是作者自用的工具，现按原样开源。Web 界面为简体中文。

## 功能

- **通过 Buffer 发布**（GraphQL API）：发到你在 Buffer 里绑定的 X、Threads、Instagram、Facebook 主页、LinkedIn、TikTok 频道。支持文字、图片和视频，可以添加多个 Buffer 组织。
- **直接发布到 Bluesky**（AT Protocol，使用 App Password）：自动识别链接和话题标签，压缩过大的图片，通过 `video.bsky.app` 上传视频，可以给帖子加成人/敏感内容的自我标注。
- **发送到 Telegram**：通过你自己创建的机器人，把素材发到频道或群组。
- **定时扫描素材文件夹**：
  - 递归扫描子文件夹，跳过 `@eaDir`、`#recycle` 和隐藏文件。
  - 记录每个文件的 SHA-256，同一个文件不会重复发到同一个账号。
  - 跳过超过 140 秒的视频（用 `ffprobe` 检测）。
  - 可以按固定间隔（分钟到月）在活跃时段内运行，时段可以跨午夜（例如 `20:00~01:00`）；也可以每天在固定时间点运行。
- **文案管理**：用 `---` 分隔多条文案随机选用，文案库支持分类，同一条文案在冷却期内不会重复使用（默认 7 天），并保留修改历史。
- **可选的 AI 辅助**：使用你自己的 OpenAI 或 Google Gemini API key，生成文案草稿，或根据历史数据建议发布计划。
- **队列、历史和基础数据**：待发队列、可搜索的发布历史、从平台同步的互动数据，以及表现最好的素材列表，可以重新加入队列。
- **用户和权限**：内置管理员账号，另外可以添加操作员和只读用户，并按页面分配权限（HTTP Basic Auth）。
- **Buffer 媒体中转**：Buffer 需要通过公网地址下载素材，所以每条媒体帖子会生成一个 `/public-media/{token}` 随机链接，48 小时后失效。其他所有页面和接口都需要登录。

## 限制

- 同一个数据目录只能运行一个容器实例（SQLite）。
- 通过 Buffer 发图片或视频时，需要让 `/public-media/*` 能从公网通过 HTTPS 访问，例如使用 Cloudflare Tunnel。
- 数据统计取决于 Buffer 和 Bluesky 返回的内容，可能不完整。
- 目前还没有自动化测试。

## 环境要求

- Docker 和 Docker Compose v2
- 一个存放图片和视频的文件夹，容器需要能读取
- 至少一个发布渠道：
  - **Buffer**：Buffer 账号和 API key（Buffer → Settings → API）。发图片或视频还需要一个能从公网访问本应用的 HTTPS 地址（见下文「Buffer 媒体中转」）。
  - **Bluesky**：账号 handle 和 [App Password](https://bsky.app/settings/app-passwords)。
  - **Telegram**：从 `@BotFather` 获取的机器人 token，并把机器人加入你的频道或群组。
- 可选：OpenAI 或 Gemini 的 API key，用于 AI 功能。

## 快速开始

```bash
git clone https://github.com/MbNny/autosocial.git
cd autosocial
cp docker-compose.example.yml docker-compose.yml
cp .env.example .env
# 编辑 .env：设置 AUTOSOCIAL_ADMIN_PASSWORD 和 AUTOSOCIAL_TZ
# 编辑 docker-compose.yml：把 "/volume1" 改成你的素材文件夹
docker compose up -d --build
```

打开 `http://<主机IP>:8090`，用户名 `admin`，密码是 `.env` 里设置的密码。登录后在「设置」里添加 Buffer API key、Bluesky 账号或 Telegram 机器人。

## 配置

配置通过环境变量设置。写在 `.env` 里即可，Compose 会自动读取。

| 变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `AUTOSOCIAL_ADMIN_PASSWORD` | **是** | – | 内置管理员的密码。如果为空且没有其他用户，后台接口会返回 503。之后可以在界面里修改。 |
| `AUTOSOCIAL_ADMIN_USER` | 否 | `admin` | 内置管理员的用户名。 |
| `AUTOSOCIAL_TZ` | 否 | 先读 `TZ`，否则 `UTC` | IANA 时区名（例如 `Asia/Shanghai`、`Asia/Singapore`），用于排程、活跃时段和界面时钟。 |
| `AUTOSOCIAL_DATA_DIR` | 否 | `/app/data` | 数据库、设置、缩略图和备份的位置，请挂载为数据卷。 |
| `AUTOSOCIAL_MEDIA_DIR` | 否 | `/app/nas_root` | 容器内素材库的根目录。 |
| `OPENAI_API_KEY` | 否 | – | 界面里没有保存 AI key 时使用的默认 key。 |
| `XBOT_AI_MODEL` | 否 | – | 界面里没有保存模型时使用的默认模型名。 |
| `CLOUDFLARED_TOKEN` | 仅使用隧道时 | – | 可选 `cloudflared` 服务的 Cloudflare Tunnel token。 |

在界面里填写的 API key（Buffer、Bluesky、Telegram、AI）保存在数据目录里，不会打包进镜像。

## Buffer 媒体中转（可选）

Buffer 需要从公网地址下载素材，所以通过 Buffer 发图片或视频时，`/public-media/*` 必须能通过 HTTPS 访问。可以用 Cloudflare Tunnel 实现：

1. 在 Cloudflare Zero Trust 里创建一个隧道和一个公共主机名（例如 `media.example.com`），指向 `http://localhost:8090`。
2. **把这个主机名限制在路径 `^/public-media/.*$`**，其他路径一律返回 404。后台虽然有登录保护，但仍然不应该暴露在公网上。
3. 把隧道 token 写进 `.env` 的 `CLOUDFLARED_TOKEN`，然后用 `docker compose --profile tunnel up -d` 启动。
4. 在界面里把 Buffer 设置里的「公网媒体域名」设为 `https://media.example.com`。

只发文字的 Buffer 帖子、Bluesky 和 Telegram 都不需要这个中转。

## 数据、备份和升级

- 所有数据都在 `./data` 里（`xbot.db`、设置、缩略图、备份），请备份这个文件夹。
- 应用每天会自动把 SQLite 数据库备份到 `data/backups`，保留最近 14 份。也可以在「设置」里手动备份。
- 升级：`git pull && docker compose up -d --build`。数据库结构的变化会在启动时自动迁移。

## 安全提示

- 请设置足够强的 `AUTOSOCIAL_ADMIN_PASSWORD`。Basic Auth 每次请求都会发送密码，请使用 HTTPS，或者只在局域网或 VPN 内访问。
- 不要提交 `docker-compose.yml`、`.env` 或 `data/`。
- 只把 `/public-media/*` 暴露到公网（见上文）。
- 自动发帖需要遵守各平台的服务条款，使用前请自行确认。

## 许可证

[MIT](LICENSE)
