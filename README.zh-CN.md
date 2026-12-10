# AutoSocial

[English](README.md) | 简体中文

AutoSocial 是一个可自行部署的小型 Web 应用，用来从本地素材文件夹定时发布社交媒体内容。它用 Python（FastAPI、APScheduler、SQLite）编写，通过 Docker 运行，可以部署在 NAS 或 Linux 服务器上。

这个项目最初是作者自用的工具，现按原样开源。Web 界面支持英文（默认）和简体中文，也可以添加其他语言（见「界面语言」）。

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
- **发布日历**：按周或按月查看每个账号的排期，筛选条件和队列相同。
- **AI 工具菜单**：智能排期（根据历史结果给素材打分、每天条数上限、帖子之间的最小间隔）、AI 批量生成文案，以及 AI 设置，都在同一个菜单里。
- **队列编辑**：修改待发或失败推文的时间和文案，按固定间隔批量改期，并可以暂停单个账号的自动发送。暂停时仍可以手动「立即发」。
- **更安全的发送**：如果发送超时、连接断开或发送途中服务重启，推文会标记为「待核对」，并去 Buffer 查找。只有 Buffer 里确实没有时才会重新发送，避免同一条发两次。
- **Telegram 提醒**：推文最终发送失败、Buffer 频道断开、或定时取料规则的素材快用完时发送通知。每条提醒只发一次。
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
# 可选：在 .env 中用 AUTOSOCIAL_MEDIA_PATH 指定现有素材文件夹
mkdir -p media
docker compose up -d --build
```

打开 `http://127.0.0.1:8090`，用户名 `admin`，密码是 `.env` 里设置的密码。登录后在「设置」里添加 Buffer API key、Bluesky 账号或 Telegram 机器人。

## 配置

配置通过环境变量设置。写在 `.env` 里即可，Compose 会自动读取。

| 变量 | 必填 | 默认值 | 说明 |
|---|---|---|---|
| `AUTOSOCIAL_ADMIN_PASSWORD` | **是** | – | 内置管理员的密码。如果为空且没有其他用户，后台接口会返回 503。之后可以在界面里修改。 |
| `AUTOSOCIAL_ADMIN_USER` | 否 | `admin` | 内置管理员的用户名。 |
| `AUTOSOCIAL_LANG` | 否 | `en` | 默认界面语言：`en` 或 `zh-CN`。每个浏览器都可以在侧边栏底部的语言菜单里切换。 |
| `AUTOSOCIAL_TZ` | 否 | 先读 `TZ`，否则 `UTC` | IANA 时区名（例如 `Asia/Shanghai`、`Asia/Singapore`），用于排程、活跃时段和界面时钟。 |
| `AUTOSOCIAL_DATA_DIR` | 否 | `/app/data` | 数据库、设置、缩略图和备份的位置，请挂载为数据卷。 |
| `AUTOSOCIAL_MEDIA_PATH` | 否 | `./media` | Compose 挂载的宿主机素材目录。 |
| `AUTOSOCIAL_PORT` | 否 | `8090` | Compose 绑定到本机的后台端口。 |
| `AUTOSOCIAL_MEDIA_DIR` | 否 | `/app/nas_root` | 容器内素材库的根目录。 |
| `OPENAI_API_KEY` | 否 | – | 界面里没有保存 AI key 时使用的默认 key。 |
| `XBOT_AI_MODEL` | 否 | – | 界面里没有保存模型时使用的默认模型名。 |
| `CLOUDFLARED_TOKEN` | 仅使用隧道时 | – | 可选 `cloudflared` 服务的 Cloudflare Tunnel token。 |

在界面里填写的 API key（Buffer、Bluesky、Telegram、AI）保存在数据目录里，不会打包进镜像。

## 界面语言

界面原文是简体中文，运行时根据 `i18n/` 文件夹里的翻译文件切换语言。`i18n/en.json` 是英文翻译。

- **默认语言**：设置 `AUTOSOCIAL_LANG`（`en` 或 `zh-CN`）。不设置时默认英文。如果想像以前一样使用中文界面，请设为 `zh-CN`。
- **按浏览器切换**：在侧边栏底部的语言菜单里选择。选择会保存在 cookie 里，所以不同用户可以用不同语言。直接打开 `/?lang=zh-CN` 效果相同。
- **接口错误提示**也会跟随这个选择。之前已经保存下来的文字（规则备注、发送错误）和内置队列分组的名称保持原来的语言。

添加新语言：把 `i18n/en.json` 复制为 `i18n/<语言代码>.json`（例如 `i18n/ja.json`），修改 `_meta.name`，然后翻译各个值。键是中文原文，不要修改。`ui` 里的译文不要包含引号、反引号、`<`、`>`、`$`、花括号和反斜杠。重新构建镜像后，新语言就会出现在菜单里。

## 没有 NAS 时的部署方式

只要能运行 Docker 就能运行 AutoSocial。无论选哪种方式，都要设置 `AUTOSOCIAL_ADMIN_PASSWORD`，并且把数据目录（`AUTOSOCIAL_DATA_DIR`）和素材目录（`AUTOSOCIAL_MEDIA_DIR`）放在持久化存储上，否则更换容器后数据库和已发文件记录都会丢失。

| 方式 | 费用 | 说明 |
|---|---|---|
| **VPS**（推荐）：Hetzner、DigitalOcean、Vultr、Linode（Akamai）、AWS Lightsail | 小规格约每月 4–6 美元 | 安装 Docker 和 Docker Compose，把素材上传到服务器上的一个文件夹，在 `docker-compose.yml` 里把素材卷指向它，然后运行 `docker compose up -d --build`。不要通过普通 HTTP 直接开放 8090 端口：请放在带 HTTPS 的反向代理后面，或者通过 VPN、SSH 隧道访问。 |
| **Oracle Cloud 永久免费**（ARM 实例） | 免费 | 用法和 VPS 相同。注册账号和申请免费 ARM 资源可能比较难通过。 |
| **Fly.io、Railway、Render** | 按用量计费，可能产生额外费用 | 数据目录和素材目录都需要持久化卷，卷或常驻实例可能需要付费。只能运行一个实例（SQLite）。 |
| **旧电脑或树莓派**，配合 Cloudflare Tunnel | 只有电费 | 部署方式和 NAS 相同。机器需要一直开着才能按时发帖。隧道只用于 `/public-media/*`（见下文）。 |

## Buffer 媒体中转（可选）

Buffer 需要从公网地址下载素材，所以通过 Buffer 发图片或视频时，`/public-media/*` 必须能通过 HTTPS 访问。可以用 Cloudflare Tunnel 实现：

1. 在 Cloudflare Zero Trust 里创建一个隧道和一个公共主机名（例如 `media.example.com`），指向 `http://media-relay:8080`。
2. 内置中转仅允许 GET 和 HEAD 请求访问格式正确的公开媒体路径。确认公网域名访问 `/` 和 `/api/accounts` 时均返回 404。
3. 把隧道 token 写进 `.env` 的 `CLOUDFLARED_TOKEN`，然后用 `docker compose --profile media-tunnel up -d` 启动。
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
