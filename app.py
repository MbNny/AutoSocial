import asyncio
import base64
import functools
import html
import hashlib
import hmac
import http.client
import json
import os
import random
import re
import shutil
import sqlite3
import subprocess
import tempfile
import mimetypes
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass
from datetime import timezone
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from fastapi import BackgroundTasks, Body, FastAPI, File, Form, HTTPException, Request as WebRequest, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

TZ = ZoneInfo(os.environ.get("AUTOSOCIAL_TZ") or os.environ.get("TZ") or "UTC")
DATA_DIR = Path(os.environ.get("AUTOSOCIAL_DATA_DIR", "/app/data")).resolve()
AI_SETTINGS_PATH = DATA_DIR / ".ai-settings.json"
UPLOAD_DIR = DATA_DIR / "uploads"
SCREENSHOT_DIR = DATA_DIR / "screenshots"
DB_PATH = DATA_DIR / "xbot.db"
NAS_ROOT = Path(os.environ.get("AUTOSOCIAL_MEDIA_DIR", "/app/nas_root")).resolve()

VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
MEDIA_EXTS = VIDEO_EXTS | IMAGE_EXTS
MAX_VIDEO_SECONDS = 140.0

UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
THUMB_DIR = DATA_DIR / "thumbs"
THUMB_DIR.mkdir(parents=True, exist_ok=True)

# ---------------------------------------------------------------------------
# Interface language (i18n)
# The UI source text is Simplified Chinese (zh-CN). Every other language is one
# file, i18n/<code>.json, that maps the Chinese source strings to translations:
#   {"_meta": {"name": "English"}, "ui": {...}, "server": {...}}
# "ui" entries replace whole text fragments of the web page; "server" entries
# replace text inside API error messages. To add a language, copy en.json to
# i18n/<code>.json and translate the values.
# ---------------------------------------------------------------------------
I18N_DIR = Path(os.environ.get("AUTOSOCIAL_I18N_DIR") or (Path(__file__).resolve().parent / "i18n"))
SOURCE_LANG = "zh-CN"
LANG_COOKIE = "autosocial_lang"
# A run of page text that contains CJK, bounded by quotes, tags, template
# placeholders or line breaks. The same pattern finds the keys in en.json.
_UI_SEGMENT = re.compile(r"[^\n'\"`<>{}$\\]*[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef][^\n'\"`<>{}$\\]*")
# Characters that would break the HTML/JS context a fragment sits in.
_UI_UNSAFE = str.maketrans({"'": "\u2019", '"': "\u201d", "`": "\u2018", "<": "\u2039", ">": "\u203a", "$": "", "{": "(", "}": ")", "\\": "/"})


def _load_languages() -> dict:
    langs = {SOURCE_LANG: {"name": "简体中文", "ui": {}, "server": []}}
    if I18N_DIR.is_dir():
        for f in sorted(I18N_DIR.glob("*.json")):
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                print(f"[i18n] skipping {f.name}: {exc}")
                continue
            ui = {str(k): str(v).translate(_UI_UNSAFE) for k, v in (data.get("ui") or {}).items()}
            server = sorted(((str(k), str(v)) for k, v in (data.get("server") or {}).items() if k), key=lambda kv: -len(kv[0]))
            langs[f.stem] = {"name": (data.get("_meta") or {}).get("name") or f.stem, "ui": ui, "server": server}
    return langs


LANGUAGES = _load_languages()


def match_lang(code) -> Optional[str]:
    """Map 'en', 'en-US', 'zh', 'zh-cn' ... to an available language code."""
    if not isinstance(code, str) or not code.strip():
        return None
    code = code.strip().replace("_", "-").lower()
    for k in LANGUAGES:
        if k.lower() == code:
            return k
    base = code.split("-")[0]
    for k in LANGUAGES:
        if k.split("-")[0].lower() == base:
            return k
    return None


DEFAULT_LANG = match_lang(os.environ.get("AUTOSOCIAL_LANG") or "en") or ("en" if "en" in LANGUAGES else SOURCE_LANG)


def request_lang(request) -> str:
    """?lang= wins, then the language cookie, then AUTOSOCIAL_LANG."""
    return (match_lang(request.query_params.get("lang"))
            or match_lang(request.cookies.get(LANG_COOKIE))
            or DEFAULT_LANG)


def translate_ui(text: str, lang: str) -> str:
    table = LANGUAGES.get(lang, {}).get("ui")
    if not table:
        return text

    def sub(m):
        seg = m.group(0)
        core = seg.strip()
        tr = table.get(core)
        if tr is None:
            return seg
        lead = seg[:len(seg) - len(seg.lstrip())]
        trail = seg[len(seg.rstrip()):]
        return lead + tr + trail

    return _UI_SEGMENT.sub(sub, text)


def translate_server(text, lang: str):
    """Translate a server message (e.g. an error detail). Non-strings pass through."""
    pairs = LANGUAGES.get(lang, {}).get("server")
    if not pairs or not isinstance(text, str):
        return text
    for src, dst in pairs:
        if src in text:
            text = text.replace(src, dst)
    return text


def translate_labels(labels: dict, lang: str) -> dict:
    return {k: translate_server(v, lang) for k, v in labels.items()}


publish_lock = asyncio.Lock()
watch_lock = asyncio.Lock()
native_analytics_lock = asyncio.Lock()
scheduler = AsyncIOScheduler(timezone=TZ)


def safe_account_name(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]", "", (name or "").strip())
    return cleaned or "default"


def parse_hhmm(val: str, default_h: int, default_m: int):
    try:
        parts = val.strip().split(":")
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h, m
    except Exception:
        pass
    return default_h, default_m


def is_in_active_window(dt: datetime, active_start: str, active_end: str) -> bool:
    sh, sm = parse_hhmm(active_start, 0, 0)
    eh, em = parse_hhmm(active_end, 23, 59)
    cur_m = dt.hour * 60 + dt.minute
    start_m = sh * 60 + sm
    end_m = eh * 60 + em
    if start_m <= end_m:
        return start_m <= cur_m <= end_m
    return cur_m >= start_m or cur_m <= end_m


def align_to_active_window(dt: datetime, active_start: str, active_end: str) -> datetime:
    if is_in_active_window(dt, active_start, active_end):
        return dt
    sh, sm = parse_hhmm(active_start, 0, 0)
    cand = dt.replace(hour=sh, minute=sm, second=0, microsecond=0)
    if cand <= dt:
        cand += timedelta(days=1)
    return cand


def calc_next_watch_run(now_dt: datetime, rule) -> datetime:
    mode = rule["schedule_mode"] if "schedule_mode" in rule.keys() and rule["schedule_mode"] else "interval"
    if mode == "slots":
        raw_slots = rule["time_slots"] if "time_slots" in rule.keys() and rule["time_slots"] else ""
        parsed = []
        for token in re.split(r"[,，\s]+", raw_slots.strip()):
            if ":" in token:
                h, m = parse_hhmm(token, -1, -1)
                if h >= 0:
                    parsed.append((h, m))
        parsed = sorted(set(parsed))
        if parsed:
            for h, m in parsed:
                cand = now_dt.replace(hour=h, minute=m, second=0, microsecond=0)
                if cand > now_dt + timedelta(seconds=30):
                    return cand
            h0, m0 = parsed[0]
            return (now_dt + timedelta(days=1)).replace(hour=h0, minute=m0, second=0, microsecond=0)

    unit = rule["interval_unit"] if "interval_unit" in rule.keys() and rule["interval_unit"] else "minutes"
    val = float((rule["interval_value"] if "interval_value" in rule.keys() and rule["interval_value"] is not None else rule["interval_hours"]) or 60)
    if unit == "months":
        import calendar
        m_add = max(1, int(round(val)))
        total_m = (now_dt.month - 1) + m_add
        y = now_dt.year + total_m // 12
        m = total_m % 12 + 1
        d = min(now_dt.day, calendar.monthrange(y, m)[1])
        nxt = now_dt.replace(year=y, month=m, day=d)
    elif unit == "weeks":
        nxt = now_dt + timedelta(weeks=val)
    elif unit == "days":
        nxt = now_dt + timedelta(days=val)
    elif unit == "hours":
        nxt = now_dt + timedelta(hours=val)
    else:
        nxt = now_dt + timedelta(minutes=val)
    a_start = rule["active_start"] if "active_start" in rule.keys() and rule["active_start"] else "00:00"
    a_end = rule["active_end"] if "active_end" in rule.keys() and rule["active_end"] else "23:59"
    return align_to_active_window(nxt, a_start, a_end)


def pick_watch_caption(template: str, file_stem: str) -> str:
    raw = (template or "").replace("\r\n", "\n").strip()
    if not raw:
        return ""
    chunks = [c.strip() for c in re.split(r"\n\s*---\s*\n", raw) if c.strip()]
    chosen = random.choice(chunks) if chunks else raw
    return chosen.replace("{name}", file_stem).strip()


def calc_delete_at(base_dt: datetime, retain_hours: float, del_jitter_mins: float) -> Optional[str]:
    if not retain_hours or retain_hours <= 0:
        return None
    dt = base_dt + timedelta(hours=float(retain_hours))
    if del_jitter_mins and del_jitter_mins > 0:
        dt = dt + timedelta(seconds=random.randint(0, int(float(del_jitter_mins) * 60)))
    return dt.isoformat(timespec="seconds")


def get_db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with get_db() as conn:
        conn.execute("BEGIN")
        conn.execute("""CREATE TABLE IF NOT EXISTS archived_accounts (
            name TEXT PRIMARY KEY COLLATE NOCASE, platform TEXT NOT NULL,
            connector TEXT NOT NULL, archived_at TEXT NOT NULL
        )""")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS posts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT NOT NULL DEFAULT 'default',
                content TEXT NOT NULL,
                image_path TEXT,
                scheduled_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                error_msg TEXT,
                screenshot_path TEXT,
                tweet_url TEXT,
                delete_at TEXT,
                deleted_at TEXT,
                created_at TEXT NOT NULL,
                sent_at TEXT
            )
            """
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS content_categories (
                id INTEGER PRIMARY KEY, name TEXT NOT NULL COLLATE NOCASE UNIQUE,
                time TEXT NOT NULL, weekdays TEXT NOT NULL, enabled INTEGER NOT NULL,
                version INTEGER NOT NULL DEFAULT 1, last_slot TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS content_drafts (
                id INTEGER PRIMARY KEY, author_id INTEGER NOT NULL, body TEXT NOT NULL,
                category_id INTEGER, status TEXT NOT NULL DEFAULT 'draft', version INTEGER NOT NULL DEFAULT 1,
                review_note TEXT NOT NULL DEFAULT '', updated_at TEXT NOT NULL,
                run_count INTEGER NOT NULL DEFAULT 0, repeat_limit INTEGER NOT NULL DEFAULT 0,
                last_queued TEXT, schedule_error TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS content_deliveries (
                draft_id INTEGER NOT NULL, run INTEGER NOT NULL, post_id INTEGER NOT NULL UNIQUE,
                account TEXT NOT NULL, remote_status TEXT, remote_error TEXT,
                checked_at TEXT, published_at TEXT, PRIMARY KEY (draft_id, run, post_id)
            )
        """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_content_drafts_category ON content_drafts(category_id, status)")
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(posts)").fetchall()]
        if "account" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN account TEXT NOT NULL DEFAULT 'default'")
        if "tweet_url" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN tweet_url TEXT")
        if "delete_at" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN delete_at TEXT")
        if "deleted_at" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN deleted_at TEXT")
        if "sha256" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN sha256 TEXT")
        if "file_name" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN file_name TEXT")
        if "queue_group" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN queue_group TEXT NOT NULL DEFAULT '默认队列'")
        if "retry_count" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN retry_count INTEGER NOT NULL DEFAULT 0")
        if "buffer_post_id" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN buffer_post_id TEXT")
        if "attempt_at" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN attempt_at TEXT")

        if "platform" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN platform TEXT")
        if "connector" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN connector TEXT")
        if "remote_post_id" not in cols:
            conn.execute("ALTER TABLE posts ADD COLUMN remote_post_id TEXT")

        conn.execute(
            """UPDATE posts
               SET platform = CASE WHEN buffer_post_id LIKE 'at://%' THEN 'bsky' ELSE 'x' END,
                   connector = CASE WHEN buffer_post_id LIKE 'at://%' THEN 'atproto' ELSE 'buffer' END,
                   remote_post_id = buffer_post_id
               WHERE buffer_post_id IS NOT NULL AND remote_post_id IS NULL"""
        )
        conn.execute(
            """UPDATE posts SET platform = 'x' WHERE platform IS NULL AND
               (tweet_url LIKE 'https://x.com/%' OR tweet_url LIKE 'https://twitter.com/%')"""
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS media_tokens (
                token TEXT PRIMARY KEY,
                file_path TEXT NOT NULL,
                mime_type TEXT NOT NULL,
                post_id INTEGER,
                expires_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS queue_groups (
                name TEXT PRIMARY KEY,
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute("UPDATE posts SET status = 'uncertain', error_msg = '待核对：服务重启时正在发送' WHERE status = 'running'")
        now_seed = datetime.now(TZ).isoformat(timespec="seconds")
        for gname in ("默认队列", "爆款重发"):
            conn.execute("INSERT OR IGNORE INTO queue_groups (name, created_at) VALUES (?, ?)", (gname, now_seed))

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tweet_analytics (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER UNIQUE,
                account TEXT NOT NULL,
                tweet_url TEXT UNIQUE,
                sha256 TEXT,
                file_name TEXT,
                content TEXT,
                sent_at TEXT,
                views INTEGER NOT NULL DEFAULT 0,
                likes INTEGER NOT NULL DEFAULT 0,
                reposts INTEGER NOT NULL DEFAULT 0,
                replies INTEGER NOT NULL DEFAULT 0,
                bookmarks INTEGER NOT NULL DEFAULT 0,
                fetched_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS analytics_sources (
                account TEXT PRIMARY KEY, platform TEXT NOT NULL, access_token TEXT NOT NULL
            )"""
        )
        conn.execute(
            """CREATE TABLE IF NOT EXISTS native_post_metrics (
                post_id INTEGER PRIMARY KEY, native_id TEXT NOT NULL, metrics TEXT, fetched_at TEXT, checked_at TEXT
            )"""
        )
        for _r in conn.execute(
            """SELECT p.id, p.platform, p.tweet_url FROM posts p
               LEFT JOIN native_post_metrics n ON n.post_id = p.id
               WHERE p.status = 'sent' AND p.tweet_url IS NOT NULL AND p.tweet_url != ''
                 AND p.platform IN ('x', 'threads') AND n.post_id IS NULL"""
        ).fetchall():
            _nid = None
            _u = (_r["tweet_url"] or "").strip()
            if _r["platform"] == "x":
                _m = re.fullmatch(r"https?://(?:www\.)?(?:x\.com|twitter\.com)/[^/]+/status/(\d+)(?:[/?#].*)?", _u)
                _nid = _m.group(1) if _m else None
            elif _r["platform"] == "threads":
                _m = re.search(r"/(\d{10,32})(?:[/?#].*)?$", _u)
                _nid = _m.group(1) if _m else None
            if _nid:
                conn.execute("INSERT OR IGNORE INTO native_post_metrics (post_id, native_id) VALUES (?, ?)", (_r["id"], _nid)
        )
        ana_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tweet_analytics)")}
        if "remote_post_id" not in ana_cols:
            conn.execute("ALTER TABLE tweet_analytics ADD COLUMN remote_post_id TEXT")
        if "buffer_post_id" in ana_cols:
            conn.execute(
                """UPDATE tweet_analytics SET remote_post_id = buffer_post_id
                   WHERE remote_post_id IS NULL AND buffer_post_id IS NOT NULL"""
            )
        # Repair bookmark counts inflated by the old metric parser.
        conn.execute("UPDATE tweet_analytics SET bookmarks = bookmarks / 1000000000 WHERE bookmarks >= 1000000000 AND bookmarks % 1000000000 = 0")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS text_assets (
                id INTEGER PRIMARY KEY,
                content TEXT NOT NULL UNIQUE,
                category TEXT NOT NULL DEFAULT '',
                deleted_at TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        text_asset_cols = {r["name"] for r in conn.execute("PRAGMA table_info(text_assets)")}
        if "category" not in text_asset_cols:
            conn.execute("ALTER TABLE text_assets ADD COLUMN category TEXT NOT NULL DEFAULT ''")
        if "deleted_at" not in text_asset_cols:
            conn.execute("ALTER TABLE text_assets ADD COLUMN deleted_at TEXT")
        conn.execute(
            """CREATE TABLE IF NOT EXISTS text_asset_versions (
                   content TEXT PRIMARY KEY,
                   asset_id INTEGER NOT NULL REFERENCES text_assets(id)
               )"""
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS planning_samples (
                analytics_id INTEGER PRIMARY KEY,
                views INTEGER NOT NULL,
                interactions INTEGER NOT NULL,
                observed_at TEXT NOT NULL
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS watch_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT NOT NULL,
                nas_folder TEXT NOT NULL,
                caption_template TEXT NOT NULL,
                interval_hours REAL NOT NULL DEFAULT 60,
                next_run_at TEXT NOT NULL,
                jitter INTEGER NOT NULL DEFAULT 1,
                delete_after_hours REAL NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_note TEXT,
                created_at TEXT NOT NULL
            )
            """
        )
        wr_cols = [r["name"] for r in conn.execute("PRAGMA table_info(watch_rules)").fetchall()]
        if "caption_category" not in wr_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN caption_category TEXT NOT NULL DEFAULT ''")
        if "delete_after_hours" not in wr_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN delete_after_hours REAL NOT NULL DEFAULT 0")
        if "del_jitter_minutes" not in wr_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN del_jitter_minutes REAL NOT NULL DEFAULT 30")
        if "schedule_mode" not in wr_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN schedule_mode TEXT NOT NULL DEFAULT 'interval'")
        if "time_slots" not in wr_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN time_slots TEXT NOT NULL DEFAULT ''")
        if "active_start" not in wr_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN active_start TEXT NOT NULL DEFAULT '00:00'")
        if "active_end" not in wr_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN active_end TEXT NOT NULL DEFAULT '23:59'")
        if "queue_group" not in wr_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN queue_group TEXT NOT NULL DEFAULT '默认队列'")
        if "interval_unit" not in wr_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN interval_unit TEXT NOT NULL DEFAULT 'minutes'")
        if "interval_value" not in wr_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN interval_value REAL")
            conn.execute("UPDATE watch_rules SET interval_value = interval_hours WHERE interval_value IS NULL")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS used_fingerprints (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                file_name TEXT NOT NULL,
                rel_path TEXT NOT NULL,
                used_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'sent',
                duration_sec REAL,
                UNIQUE(account, sha256)
            )
            """
        )
        fp_cols = [r["name"] for r in conn.execute("PRAGMA table_info(used_fingerprints)").fetchall()]
        if "status" not in fp_cols:
            conn.execute("ALTER TABLE used_fingerprints ADD COLUMN status TEXT NOT NULL DEFAULT 'sent'")
        if "duration_sec" not in fp_cols:
            conn.execute("ALTER TABLE used_fingerprints ADD COLUMN duration_sec REAL")

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL DEFAULT '',
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'viewer',
                permissions TEXT NOT NULL DEFAULT '[]',
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_login_at TEXT
            )
            """
        )
        conn.execute("INSERT OR IGNORE INTO settings (key, value) VALUES ('auto_clean_days', '-1')")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS weekly_slots (
                id INTEGER PRIMARY KEY,
                account TEXT NOT NULL,
                weekday INTEGER NOT NULL CHECK (weekday BETWEEN 0 AND 6),
                posting_time TEXT NOT NULL,
                queue_group TEXT NOT NULL,
                last_run_date TEXT,
                UNIQUE(account, weekday, posting_time)
            )
            """
        )

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fp_cache (
                rel_path TEXT PRIMARY KEY,
                size INTEGER NOT NULL,
                mtime REAL NOT NULL,
                sha256 TEXT NOT NULL
            )
            """
        )

        post_cols2 = {r["name"] for r in conn.execute("PRAGMA table_info(posts)")}
        if "origin" not in post_cols2:
            conn.execute("ALTER TABLE posts ADD COLUMN origin TEXT")
        # 文案分类 used to share the queue_groups table with 队列分组; give it its own table.
        had_text_categories = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'text_categories'").fetchone()
        conn.execute("CREATE TABLE IF NOT EXISTS text_categories (name TEXT PRIMARY KEY, created_at TEXT NOT NULL)")
        if not had_text_categories:
            used_by_queue = """(SELECT queue_group FROM posts UNION SELECT queue_group FROM weekly_slots
                                UNION SELECT queue_group FROM watch_rules)"""
            conn.execute(f"""INSERT OR IGNORE INTO text_categories (name, created_at)
                SELECT name, created_at FROM queue_groups
                WHERE name NOT IN ('默认队列', '爆款重发')
                  AND (name IN (SELECT category FROM text_assets) OR name IN (SELECT caption_category FROM watch_rules)
                       OR name NOT IN {used_by_queue})""")
            conn.execute("""INSERT OR IGNORE INTO text_categories (name, created_at)
                SELECT DISTINCT category, ? FROM text_assets WHERE category <> ''
                UNION SELECT DISTINCT caption_category, ? FROM watch_rules WHERE caption_category <> ''""", (now_seed, now_seed))
            conn.execute(f"""DELETE FROM queue_groups WHERE name NOT IN ('默认队列', '爆款重发')
                AND name IN (SELECT name FROM text_categories) AND name NOT IN {used_by_queue}""")



def get_video_duration(file_path: Path) -> Optional[float]:
    try:
        res = subprocess.run(
            [
                "ffprobe", "-v", "error",
                "-show_entries", "format=duration",
                "-of", "default=noprint_wrappers=1:nokey=1",
                str(file_path),
            ],
            capture_output=True, text=True, timeout=15,
        )
        val = res.stdout.strip()
        return float(val) if val else None
    except Exception:
        return None


def compute_sha256_cached(file_path: Path, rel_path: str) -> str:
    st = file_path.stat()
    with get_db() as conn:
        row = conn.execute("SELECT size, mtime, sha256 FROM fp_cache WHERE rel_path = ?", (rel_path,)).fetchone()
        if row and row["size"] == st.st_size and abs(row["mtime"] - st.st_mtime) < 0.001:
            return row["sha256"]

    h = hashlib.sha256()
    with file_path.open("rb") as f:
        while True:
            chunk = f.read(4 * 1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    digest = h.hexdigest()

    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO fp_cache (rel_path, size, mtime, sha256) VALUES (?, ?, ?, ?)",
            (rel_path, st.st_size, st.st_mtime, digest),
        )
    return digest


def get_bsky_accounts() -> dict:
    with get_db() as conn:
        row = conn.execute("SELECT value FROM settings WHERE key = 'bsky_accounts'").fetchone()
    if not row or not row["value"]:
        return {}
    try:
        data = json.loads(row["value"])
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_bsky_accounts(accounts: dict):
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('bsky_accounts', ?)",
            (json.dumps(accounts, ensure_ascii=False),),
        )


def bsky_xrpc_json(url: str, method: str = "GET", payload: Optional[dict] = None, bearer: Optional[str] = None, timeout: int = 45) -> dict:
    headers = {"User-Agent": "x-bot-nas/1.0"}
    data_bytes = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        data_bytes = json.dumps(payload).encode("utf-8")
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    req = urllib.request.Request(url, data=data_bytes, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        err_txt = e.read().decode("utf-8", errors="ignore")[:400]
        raise RuntimeError(f"Bluesky HTTP {e.code}: {err_txt}")
    except Exception as e:
        raise RuntimeError(f"Bluesky 请求失败: {e}")


def bsky_xrpc_bytes(url: str, raw_bytes: bytes, content_type: str, bearer: str, timeout: int = 120) -> dict:
    headers = {
        "Content-Type": content_type,
        "Authorization": f"Bearer {bearer}",
        "User-Agent": "x-bot-nas/1.0",
    }
    req = urllib.request.Request(url, data=raw_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as e:
        err_raw = e.read().decode("utf-8", errors="ignore")
        if e.code == 409:
            try:
                err_json = json.loads(err_raw)
                if isinstance(err_json, dict) and err_json.get("jobId"):
                    return err_json
            except Exception:
                pass
        raise RuntimeError(f"Bluesky 上传 HTTP {e.code}: {err_raw[:400]}")
    except Exception as e:
        raise RuntimeError(f"Bluesky 上传失败: {e}")


def bsky_create_session(handle: str, app_password: str, pds_url: str = "https://bsky.social") -> dict:
    base = (pds_url or "https://bsky.social").strip().rstrip("/")
    if base and not base.startswith(("http://", "https://")):
        base = "https://" + base
    ident = handle.strip().lstrip("@")
    if ident and "." not in ident and "@" not in ident:
        ident = f"{ident}.bsky.social"
    sess = bsky_xrpc_json(
        f"{base}/xrpc/com.atproto.server.createSession",
        method="POST",
        payload={"identifier": ident, "password": app_password.strip()},
    )
    did_doc = sess.get("didDoc") or {}
    for svc in did_doc.get("service") or []:
        if svc.get("id") == "#atproto_pds" and svc.get("serviceEndpoint"):
            base = svc["serviceEndpoint"].rstrip("/")
            break
    sess["_pds_url"] = base
    return sess


def bsky_extract_facets(text: str) -> list:
    facets = []
    # URLs
    for m in re.finditer(r"https?://[^\s<>()]+", text):
        url_str = m.group(0).rstrip(".,!?;:)'")
        b_start = len(text[:m.start()].encode("utf-8"))
        b_end = b_start + len(url_str.encode("utf-8"))
        facets.append({
            "index": {"byteStart": b_start, "byteEnd": b_end},
            "features": [{"$type": "app.bsky.richtext.facet#link", "uri": url_str}],
        })
    # Hashtags
    for m in re.finditer(r"(?:^|\s)(#[^\s#.,!?;:]+)", text):
        tag_full = m.group(1)
        tag_val = tag_full[1:]
        if not tag_val or len(tag_val) > 64:
            continue
        start_char = m.start(1)
        b_start = len(text[:start_char].encode("utf-8"))
        b_end = b_start + len(tag_full.encode("utf-8"))
        facets.append({
            "index": {"byteStart": b_start, "byteEnd": b_end},
            "features": [{"$type": "app.bsky.richtext.facet#tag", "tag": tag_val}],
        })
    return facets


def bsky_get_video_dimensions(file_path: Path) -> Optional[dict]:
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height", "-of", "json", str(file_path)],
            capture_output=True, text=True, timeout=15,
        )
        info = json.loads(res.stdout or "{}")
        streams = info.get("streams") or []
        if streams and streams[0].get("width") and streams[0].get("height"):
            return {"width": int(streams[0]["width"]), "height": int(streams[0]["height"])}
    except Exception:
        pass
    return None


def bsky_publish_sync(acc_cfg: dict, content: str, image_path: Optional[str]) -> dict:
    pds = (acc_cfg.get("pds_url") or "https://bsky.social").strip().rstrip("/")
    sess = bsky_create_session(acc_cfg["handle"], acc_cfg["app_password"], pds)
    pds = sess["_pds_url"]
    jwt = sess["accessJwt"]
    did = sess["did"]
    handle = sess.get("handle") or acc_cfg["handle"]

    embed = None
    if image_path:
        fpath = Path(image_path)
        if not fpath.is_file():
            raise RuntimeError(f"媒体文件不存在: {image_path}")
        if fpath.suffix.lower() in VIDEO_EXTS:
            pds_host = re.sub(r"^https?://", "", pds).split("/")[0]
            exp_ts = int(datetime.now(timezone.utc).timestamp()) + 1800
            sa = bsky_xrpc_json(
                f"{pds}/xrpc/com.atproto.server.getServiceAuth?aud=did:web:{pds_host}&lxm=com.atproto.repo.uploadBlob&exp={exp_ts}",
                method="GET",
                bearer=jwt,
            )
            svc_token = sa.get("token")
            if not svc_token:
                raise RuntimeError("Bluesky 未返回视频服务认证 Token（请确认账号邮箱已验证）")

            import urllib.parse
            qs = urllib.parse.urlencode({"did": did, "name": fpath.name})
            up_res = bsky_xrpc_bytes(
                f"https://video.bsky.app/xrpc/app.bsky.video.uploadVideo?{qs}",
                fpath.read_bytes(),
                "video/mp4",
                svc_token,
                timeout=180,
            )
            blob = up_res.get("blob")
            job_id = up_res.get("jobId")
            if not blob and job_id:
                import time
                for _ in range(60):
                    time.sleep(2)
                    js = bsky_xrpc_json(f"https://video.bsky.app/xrpc/app.bsky.video.getJobStatus?jobId={urllib.parse.quote(job_id)}", method="GET", bearer=svc_token)
                    jstatus = js.get("jobStatus") or js
                    if jstatus.get("blob"):
                        blob = jstatus["blob"]
                        break
                    if jstatus.get("state") == "JOB_STATE_FAILED":
                        raise RuntimeError(f"Bluesky 视频转码失败: {jstatus.get('error') or jstatus.get('message')}")
            if not blob:
                raise RuntimeError("Bluesky 视频处理超时，未返回 blob")
            embed = {"$type": "app.bsky.embed.video", "video": blob}
            dims = bsky_get_video_dimensions(fpath)
            if dims:
                embed["aspectRatio"] = dims
        else:
            raw_img = fpath.read_bytes()
            mime, _ = mimetypes.guess_type(str(fpath))
            mime = mime or "image/jpeg"
            if len(raw_img) > 950000:
                tmp_jpg = Path(f"/tmp/bsky_{uuid.uuid4().hex}.jpg")
                try:
                    subprocess.run(["ffmpeg", "-y", "-i", str(fpath), "-vf", "scale='min(2000,iw)':-2", "-q:v", "4", str(tmp_jpg)], capture_output=True, timeout=30)
                    if tmp_jpg.is_file() and tmp_jpg.stat().st_size > 0:
                        raw_img = tmp_jpg.read_bytes()
                        mime = "image/jpeg"
                finally:
                    tmp_jpg.unlink(missing_ok=True)
            blob_res = bsky_xrpc_bytes(f"{pds}/xrpc/com.atproto.repo.uploadBlob", raw_img, mime, jwt, timeout=60)
            blob = blob_res.get("blob")
            if not blob:
                raise RuntimeError("Bluesky 图片上传未返回 blob")
            embed = {"$type": "app.bsky.embed.images", "images": [{"alt": "", "image": blob}]}

    text = (content or "").strip()
    if len(text) > 300:
        text = text[:297] + "..."
    record = {
        "$type": "app.bsky.feed.post",
        "text": text,
        "createdAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z"),
    }
    facets = bsky_extract_facets(text)
    if facets:
        record["facets"] = facets
    if embed:
        record["embed"] = embed
    self_label = (acc_cfg.get("self_label") or "").strip().lower()
    if self_label in ("porn", "sexual", "nudity", "graphic-media"):
        record["labels"] = {
            "$type": "com.atproto.label.defs#selfLabels",
            "values": [{"val": self_label}],
        }

    res = bsky_xrpc_json(
        f"{pds}/xrpc/com.atproto.repo.createRecord",
        method="POST",
        payload={"repo": did, "collection": "app.bsky.feed.post", "record": record},
        bearer=jwt,
    )
    uri = res.get("uri") or ""
    rkey = uri.split("/")[-1] if uri else ""
    web_url = f"https://bsky.app/profile/{handle}/post/{rkey}" if rkey else ""
    return {"uri": uri, "cid": res.get("cid") or "", "web_url": web_url}


BUFFER_API_URL = "https://api.buffer.com"


def get_setting(key: str, default: str = "") -> str:
    with get_db() as conn:
        r = conn.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return r["value"] if r and r["value"] is not None else default


def parse_iso(v) -> Optional[datetime]:
    if not v:
        return None
    try:
        dt = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=TZ)).astimezone(TZ)


def get_caption_cooldown_days() -> float:
    try:
        v = float(get_setting("caption_cooldown_days", "7") or 0)
    except ValueError:
        v = 7.0
    return max(0.0, v)


def caption_last_used(conn, account: str) -> dict:
    """content (trimmed) -> last time this account used it (sent, queued, or seen on X)."""
    last = {}
    rows = conn.execute(
        """SELECT content, COALESCE(sent_at, scheduled_at) t FROM posts
           WHERE account = ? AND status IN ('sent', 'deleted_on_x', 'pending', 'running', 'weekly')
           UNION ALL SELECT content, sent_at FROM tweet_analytics WHERE lower(account) = lower(?)""",
        (account, account)).fetchall()
    for r in rows:
        c = (r["content"] or "").replace("\r\n", "\n").strip()
        t = parse_iso(r["t"])
        if c and t and (c not in last or t > last[c]):
            last[c] = t
    return last


def pick_library_caption(conn, account: str, category: str, now_dt: datetime):
    """Random caption from the category, skipping ones this account used within the cooldown.
    Returns (content, note) or (None, None) when the category is empty."""
    contents = [r["content"] for r in conn.execute(
        "SELECT content FROM text_assets WHERE category = ? AND deleted_at IS NULL", (category,))]
    if not contents:
        return None, None
    days = get_caption_cooldown_days()
    if days <= 0:
        return random.choice(contents), ""
    last = caption_last_used(conn, account)
    cutoff = now_dt - timedelta(days=days)
    fresh = [c for c in contents if not last.get(c.strip()) or last[c.strip()] < cutoff]
    if fresh:
        return random.choice(fresh), ""
    # All in cooldown: pick randomly among the least-recently-used third, so it still varies.
    by_age = sorted(contents, key=lambda c: last.get(c.strip()) or now_dt)
    pool = by_age[:max(2, -(-len(by_age) // 3))]
    return random.choice(pool), f"分类里的文案都在 {days:g} 天冷却期内，已从最久没发的 {len(pool)} 条里随机选"


def _takeover_map() -> dict:
    try:
        d = json.loads(get_setting("ai_takeover", "{}") or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _save_takeover(d: dict):
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('ai_takeover', ?)", (json.dumps(d, ensure_ascii=False),))


def ai_takeover_status(account: str) -> dict:
    """AI 接管: while an account has pending AI-plan posts and takeover is on, auto-fetch pauses.
    When the last AI post is gone, takeover ends by itself and auto-fetch resumes."""
    t = _takeover_map().get(account) or {}
    with get_db() as conn:
        r = conn.execute(
            """SELECT COUNT(*) n, MIN(scheduled_at) first_at, MAX(scheduled_at) last_at FROM posts
               WHERE account = ? AND origin = 'ai_plan' AND status IN ('pending', 'running')""", (account,)).fetchone()
    active = bool(t.get("on")) and r["n"] > 0
    return {"active": active, "on": bool(t.get("on")), "remaining": r["n"], "next_at": r["first_at"], "until": r["last_at"],
            "since": t.get("since"), "ended_at": t.get("ended_at")}


def end_takeover(account: str, reason: str):
    d = _takeover_map()
    if account in d and d[account].get("on"):
        d[account].update(on=False, ended_at=datetime.now(TZ).isoformat(timespec="seconds"), end_reason=reason)
        _save_takeover(d)


BACKUP_DIR = DATA_DIR / "backups"
BACKUP_KEEP = 14


def backup_database(tag: str = "auto") -> str:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    name = f"xbot-{datetime.now(TZ).strftime('%Y%m%d-%H%M%S')}-{tag}.db"
    src = sqlite3.connect(str(DB_PATH))
    dst = sqlite3.connect(str(BACKUP_DIR / name))
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    for old in sorted(BACKUP_DIR.glob("xbot-*.db"), key=lambda x: x.name)[:-BACKUP_KEEP]:
        old.unlink(missing_ok=True)
    return name


def list_backups() -> list:
    if not BACKUP_DIR.is_dir():
        return []
    out = []
    for f in sorted(BACKUP_DIR.glob("xbot-*.db"), key=lambda x: x.name, reverse=True):
        st = f.stat()
        out.append({"name": f.name, "size_mb": round(st.st_size / 1048576, 1),
                    "at": datetime.fromtimestamp(st.st_mtime, TZ).isoformat(timespec="seconds")})
    return out


def known_account_names() -> list:
    try:
        ch = json.loads(get_setting("buffer_channel_map", "{}") or "{}")
    except ValueError:
        ch = {}
    return sorted(set(ch.keys()))


def normalize_account_case():
    """Analytics rows imported from different sources spell the same handle differently
    (e.g. MyBrand vs mybrand). Rewrite them to the configured spelling."""
    names = known_account_names()
    lower = {}
    for n in names:
        lower.setdefault(n.lower(), n)
    fixed = 0
    with get_db() as conn:
        for table in ("tweet_analytics", "posts", "used_fingerprints"):
            for r in conn.execute(f"SELECT DISTINCT account FROM {table}").fetchall():
                a = r["account"]
                canon = lower.get((a or "").lower())
                if a and canon and canon != a:
                    fixed += conn.execute(f"UPDATE OR IGNORE {table} SET account = ? WHERE account = ?", (canon, a)).rowcount
    return fixed


async def daily_maintenance():
    try:
        await asyncio.to_thread(backup_database, "auto")
    except Exception as exc:
        print(f"[backup] failed: {exc}")


async def periodic_maintenance():
    try:
        await asyncio.to_thread(normalize_account_case)
    except Exception as exc:
        print(f"[normalize] failed: {exc}")


_stock_cache = {}


def _per_day(rule) -> float:
    mode = rule["schedule_mode"] or "interval"
    if mode == "slots":
        return float(len({t for t in re.split(r"[,，\s]+", (rule["time_slots"] or "").strip()) if ":" in t}))
    unit = rule["interval_unit"] or "minutes"
    val = float((rule["interval_value"] if rule["interval_value"] is not None else rule["interval_hours"]) or 60)
    if val <= 0:
        return 0.0
    sh, sm = parse_hhmm(rule["active_start"] or "00:00", 0, 0)
    eh, em = parse_hhmm(rule["active_end"] or "23:59", 23, 59)
    window = (eh * 60 + em) - (sh * 60 + sm)
    if window <= 0:
        window += 1440
    window = max(window, 1)
    if unit == "minutes":
        return max(1.0, window / val)
    if unit == "hours":
        return max(1.0, window / (val * 60))
    return {"days": 1 / val, "weeks": 1 / (7 * val), "months": 1 / (30 * val)}.get(unit, 1.0)


def rule_stock(rule) -> dict:
    import time as _time
    platform = publishing_platform(rule["account"])
    key = (rule["id"], rule["nas_folder"], rule["account"], platform)
    hit = _stock_cache.get(key)
    if hit and _time.time() - hit[0] < 300:
        return hit[1]
    root_res = NAS_ROOT.resolve()
    folder = (root_res / (rule["nas_folder"] or "").strip().lstrip("/")).resolve()
    info = {"total": None, "remaining": None, "per_day": round(_per_day(rule), 2), "days_left": None}
    if folder.is_dir() and (folder == root_res or folder.is_relative_to(root_res)):
        long_dir = resolve_long_video_dir()
        rels = []
        for root_dir, subdirs, filenames in os.walk(folder):
            subdirs[:] = [d for d in subdirs if not d.startswith((".", "@", "#")) and d != "lost+found"
                          and not (long_dir and (Path(root_dir) / d).resolve() == long_dir)]
            for f in filenames:
                suffix = Path(f).suffix.lower()
                if not f.startswith((".", "@", "#")) and suffix in MEDIA_EXTS and not buffer_media_error(platform, suffix):
                    rels.append(str((Path(root_dir) / f).relative_to(root_res)))
        with get_db() as conn:
            used = conn.execute("SELECT rel_path, sha256 FROM used_fingerprints WHERE account = ?", (rule["account"],)).fetchall()
            used_paths = {r["rel_path"] for r in used}
            used_shas = {r["sha256"] for r in used}
            prefix = str(folder.relative_to(root_res)) if folder != root_res else ""
            cache = {r["rel_path"]: r["sha256"] for r in conn.execute(
                "SELECT rel_path, sha256 FROM fp_cache WHERE rel_path LIKE ?", (prefix + "%",))}
        remaining = sum(1 for r in rels if r not in used_paths and cache.get(r) not in used_shas)
        info.update(total=len(rels), remaining=remaining)
        if info["per_day"]:
            info["days_left"] = round(remaining / info["per_day"], 1)
    _stock_cache[key] = (_time.time(), info)
    return info


def get_max_video_seconds() -> float:
    try:
        v = float(get_setting("max_video_seconds", "") or MAX_VIDEO_SECONDS)
    except ValueError:
        v = MAX_VIDEO_SECONDS
    return v if v > 0 else MAX_VIDEO_SECONDS


def resolve_long_video_dir(rel: Optional[str] = None) -> Optional[Path]:
    rel = (get_setting("long_video_dir", "") if rel is None else rel).strip().strip("/")
    if not rel:
        return None
    root = NAS_ROOT.resolve()
    d = (root / rel).resolve()
    if d == root or root not in d.parents:
        return None
    return d


def move_long_video(src: Path) -> Optional[str]:
    """Move an over-length video into the long-video folder, preserving its path under the media root.
    Returns the new path relative to the media root, or None when no folder is configured."""
    dest_root = resolve_long_video_dir()
    if not dest_root:
        return None
    root = NAS_ROOT.resolve()
    src = src.resolve()
    if root not in src.parents or src == dest_root or dest_root in src.parents or not src.is_file():
        return None
    dest = dest_root / src.relative_to(root)
    dest.parent.mkdir(parents=True, exist_ok=True)
    stem, suffix, i = dest.stem, dest.suffix, 1
    while dest.exists():
        dest = dest.with_name(f"{stem} ({i}){suffix}")
        i += 1
    shutil.move(str(src), str(dest))
    return str(dest.relative_to(root))


def _json_setting(d: dict, key: str, default):
    try:
        val = json.loads(d.get(key) or "null")
    except Exception:
        return default
    return val if isinstance(val, type(default)) else default


BUFFER_SERVICE_PLATFORMS = {
    "twitter": "x", "x": "x", "instagram": "instagram", "facebook": "facebook",
    "threads": "threads", "linkedin": "linkedin", "tiktok": "tiktok",
}
BUFFER_PLATFORM_NAMES = {
    "x": "X", "instagram": "Instagram", "facebook": "Facebook Pages",
    "threads": "Threads", "linkedin": "LinkedIn", "tiktok": "TikTok",
}


def get_buffer_settings(account: Optional[str] = None) -> dict:
    """Buffer config. The primary Buffer login lives in buffer_api_key/buffer_org_id;
    extra logins live in buffer_accounts. buffer_channel_owner maps a channel alias to the
    Buffer login that owns its channel. Passing `account` returns that login's key/org."""
    with get_db() as conn:
        rows = conn.execute("SELECT key, value FROM settings WHERE key LIKE 'buffer_%' OR key = 'public_media_base'").fetchall()
    d = {r["key"]: r["value"] for r in rows}
    ch_map = {
        alias: cid for alias, cid in _json_setting(d, "buffer_channel_map", {}).items()
        if isinstance(cid, str) and cid
    }
    owners = _json_setting(d, "buffer_channel_owner", {})
    platform_by_channel = _json_setting(d, "buffer_platform_by_channel", {})
    extras = [a for a in _json_setting(d, "buffer_accounts", []) if isinstance(a, dict) and a.get("id") and a.get("api_key")]
    main = {"id": "main", "label": "主账号", "api_key": (d.get("buffer_api_key") or "").strip(), "org_id": (d.get("buffer_org_id") or "").strip()}
    logins = ([main] if main["api_key"] else []) + extras
    cfg = {
        "api_key": main["api_key"],
        "org_id": main["org_id"],
        "public_media_base": (d.get("public_media_base") or "").strip().rstrip("/"),
        "channel_map": ch_map,
        "platform_by_channel": platform_by_channel,
        "channel_platforms": {alias: platform_by_channel.get(cid, "x") for alias, cid in ch_map.items()},
        "channel_owner": owners,
        "buffer_accounts": logins,
        "extra_accounts": extras,
    }
    if account is not None:
        owner_id = owners.get(account, "main")
        login = next((a for a in logins if a["id"] == owner_id), None)
        if login:
            cfg["api_key"] = login["api_key"]
            cfg["org_id"] = login.get("org_id", "")
        elif owner_id != "main":
            cfg["api_key"] = ""
            cfg["org_id"] = ""
    return cfg


def save_buffer_settings(
    api_key: Optional[str] = None,
    org_id: Optional[str] = None,
    public_media_base: Optional[str] = None,
    channel_map: Optional[dict] = None,
    channel_owner: Optional[dict] = None,
    platform_by_channel: Optional[dict] = None,
    extras: Optional[list] = None,
):
    scalar_settings = {
        "buffer_api_key": api_key,
        "buffer_org_id": org_id,
        "public_media_base": public_media_base.strip().rstrip("/") if public_media_base is not None else None,
    }
    json_settings = {
        "buffer_channel_map": channel_map,
        "buffer_channel_owner": channel_owner,
        "buffer_platform_by_channel": platform_by_channel,
        "buffer_accounts": extras,
    }
    with get_db() as conn:
        conn.executemany("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", [
            *((key, value.strip()) for key, value in scalar_settings.items() if value is not None),
            *((key, json.dumps(value, ensure_ascii=False)) for key, value in json_settings.items() if value is not None),
        ])


def buffer_graphql(query: str, variables: Optional[dict] = None, api_key: Optional[str] = None) -> dict:
    key = (api_key or get_buffer_settings()["api_key"]).strip()
    if not key:
        raise RuntimeError("未配置 Buffer API Key，请先在顶部「Buffer API 设置」中填写")
    payload = {"query": query}
    if variables is not None:
        payload["variables"] = variables
    req = urllib.request.Request(
        BUFFER_API_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key}",
            "User-Agent": "x-bot-nas/1.0",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=45) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        err_txt = e.read().decode("utf-8", errors="ignore")[:300]
        cls = BufferUncertain if e.code >= 500 else BufferRejected
        raise cls(f"Buffer API HTTP {e.code}: {err_txt}")
    except Exception as e:
        raise BufferUncertain(f"Buffer API 请求失败: {e}")
    if body.get("errors"):
        msg = "; ".join(err.get("message", str(err)) for err in body["errors"])
        raise BufferRejected(f"Buffer GraphQL 错误: {msg}")
    return body.get("data") or {}


def create_public_media_token(file_path: Path, post_id: int) -> str:
    token = uuid.uuid4().hex
    mime_type, _ = mimetypes.guess_type(str(file_path))
    if not mime_type:
        mime_type = "video/mp4" if file_path.suffix.lower() in VIDEO_EXTS else "image/jpeg"
    exp = (datetime.now(TZ) + timedelta(hours=48)).isoformat(timespec="seconds")
    with get_db() as conn:
        conn.execute(
            "INSERT INTO media_tokens (token, file_path, mime_type, post_id, expires_at) VALUES (?, ?, ?, ?, ?)",
            (token, str(file_path), mime_type, post_id, exp),
        )
    return token


@dataclass(frozen=True)
class PublishResult:
    remote_post_id: str
    url: Optional[str] = None


class PublishConfigurationError(RuntimeError):
    pass


class BufferUncertain(RuntimeError):
    """The request may or may not have reached Buffer (timeout, dropped connection, 5xx).
    The post is then parked as 'uncertain' and reconciled against Buffer; it is never blindly resent."""


class BufferRejected(RuntimeError):
    """Buffer answered and refused or failed the request, so no post was created. Safe to retry."""


def publishing_platform(account: str) -> Optional[str]:
    if account in get_bsky_accounts():
        return "bsky"
    return get_buffer_settings()["channel_platforms"].get(account)


def buffer_media_error(platform: Optional[str], suffix: str) -> Optional[str]:
    if not suffix and platform == "instagram":
        return "Instagram 帖子必须附带图片或视频"
    if platform == "tiktok" and suffix not in {".mp4", ".mov", ".webm"}:
        return "TikTok 帖子必须附带 MP4、MOV 或 WebM 视频"
    if platform in {"instagram", "threads"} and (
        suffix == ".gif" or (suffix in VIDEO_EXTS and suffix not in {".mp4", ".mov"})
    ):
        return f"{BUFFER_PLATFORM_NAMES[platform]} 请使用静态图片或 MP4、MOV 视频"
    if platform in {"facebook", "linkedin"} and suffix == ".webm":
        return f"{BUFFER_PLATFORM_NAMES[platform]} 请使用 MP4、MOV 或 M4V 视频"
    return None


def publish_buffer_post(
    cfg: dict, account: str, platform: str, content: str, image_path: Optional[str], post_id: int,
) -> PublishResult:
    channel_id = cfg["channel_map"].get(account)
    if not cfg["api_key"]:
        raise PublishConfigurationError("未配置 Buffer API Key")
    if not channel_id:
        raise PublishConfigurationError(f"账号 [{account}] 未绑定 Buffer Channel ID")

    suffix = Path(image_path).suffix.lower() if image_path else ""
    media_error = buffer_media_error(platform, suffix)
    if media_error:
        raise PublishConfigurationError(media_error)

    due_utc = datetime.now(timezone.utc) + timedelta(seconds=30)
    post_input = {
        "text": content,
        "channelId": channel_id,
        "schedulingType": "automatic",
        "mode": "customScheduled",
        "dueAt": due_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z"),
        "assets": [],
    }
    if platform == "instagram":
        post_input["metadata"] = {"instagram": {"type": "reel" if suffix in VIDEO_EXTS else "post"}}
    elif platform == "facebook":
        post_input["metadata"] = {"facebook": {"type": "post"}}

    if image_path:
        file_path = Path(image_path)
        if not file_path.is_file():
            raise PublishConfigurationError(f"本地媒体文件不存在: {image_path}")
        base = cfg["public_media_base"]
        if not base.startswith("https://"):
            raise PublishConfigurationError("带图片/视频发帖需在 Buffer 设置填写 HTTPS 公网媒体地址")
        token = create_public_media_token(file_path, post_id)
        kind = "video" if suffix in VIDEO_EXTS else "image"
        post_input["assets"] = [{kind: {"url": f"{base}/public-media/{token}"}}]

    mutation = """
    mutation CreatePost($input: CreatePostInput!) {
      createPost(input: $input) {
        ... on PostActionSuccess { post { id } }
        ... on MutationError { message }
      }
    }
    """
    data = buffer_graphql(mutation, {"input": post_input}, cfg["api_key"])
    response = data.get("createPost") or {}
    remote_id = (response.get("post") or {}).get("id")
    if not remote_id:
        raise BufferRejected(response.get("message") or "Buffer 未返回发布记录 ID")
    return PublishResult(remote_id)


def publish_bluesky_post(config: dict, content: str, image_path: Optional[str]) -> PublishResult:
    result = bsky_publish_sync(config, content, image_path)
    return PublishResult(result["uri"], result.get("web_url"))


RECENT_BUFFER_POSTS_QUERY = """
query RecentPosts($orgId: OrganizationId!, $channelIds: [ChannelId!]) {
  posts(first: 50, input: { organizationId: $orgId, filter: { status: [draft, scheduled, sending, sent], channelIds: $channelIds } }) {
    edges { node { id text dueAt } }
  }
}
"""
RECONCILE_GRACE = timedelta(minutes=10)


def reconcile_uncertain_posts() -> dict:
    """For posts whose send result is unknown: look for the post in Buffer.
    Found -> mark sent with Buffer's id. Not found after the grace period -> pending again (safe, nothing was created).
    Anything else (Buffer unreachable, no key, no channel) -> stays uncertain and is checked next run."""
    result = {"found": 0, "requeued": 0, "waiting": 0}
    with get_db() as conn:
        rows = conn.execute("SELECT id, account, content, attempt_at FROM posts WHERE status = 'uncertain'").fetchall()
    now = datetime.now(TZ)
    for r in rows:
        account = safe_account_name(r["account"])
        cfg = get_buffer_settings(account)
        channel_id = cfg["channel_map"].get(account)
        if not cfg["api_key"] or not cfg.get("org_id") or not channel_id:
            result["waiting"] += 1
            continue
        try:
            data = buffer_graphql(RECENT_BUFFER_POSTS_QUERY, {"orgId": cfg["org_id"], "channelIds": [channel_id]}, cfg["api_key"])
        except Exception as exc:
            with get_db() as conn:
                conn.execute("UPDATE posts SET error_msg = ? WHERE id = ?", (f"待核对：查询 Buffer 失败，稍后重试 ({str(exc)[:160]})", r["id"]))
            result["waiting"] += 1
            continue
        attempt = parse_iso(r["attempt_at"]) if r["attempt_at"] else None
        want = _clean_text(r["content"] or "")
        match = None
        for e in (data.get("posts") or {}).get("edges") or []:
            node = e.get("node") or {}
            due = parse_iso(node.get("dueAt")) if node.get("dueAt") else None
            # our createPost sets dueAt to attempt + 30 s, so a match must be close to that time
            if _clean_text(node.get("text") or "") == want and attempt and due and abs((due - (attempt + timedelta(seconds=30))).total_seconds()) < 600:
                match = node
                break
        if match:
            stamp = now.isoformat(timespec="seconds")
            with get_db() as conn:
                conn.execute(
                    "UPDATE posts SET status = 'sent', sent_at = ?, buffer_post_id = ?, remote_post_id = ?, error_msg = '已核对：在 Buffer 中找到' WHERE id = ?",
                    (stamp, match["id"], match["id"], r["id"]),
                )
            result["found"] += 1
        elif attempt is None or now - attempt >= RECONCILE_GRACE:
            with get_db() as conn:
                conn.execute(
                    "UPDATE posts SET status = 'pending', scheduled_at = ?, error_msg = '已核对：Buffer 中没有找到，重新发送' WHERE id = ?",
                    (now.isoformat(timespec="seconds"), r["id"]),
                )
            result["requeued"] += 1
        else:
            result["waiting"] += 1
    return result


async def reconcile_buffer_job():
    await asyncio.to_thread(reconcile_uncertain_posts)


async def publish_post_by_id(post_id: int):
    async with publish_lock:
        with get_db() as conn:
            row = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
            if not row or row["status"] not in ("pending", "failed"):
                return

        account = safe_account_name(row["account"])
        bsky_config = get_bsky_accounts().get(account)
        connector = row["connector"] or (
            "atproto" if row["platform"] == "bsky" or (not row["platform"] and bsky_config is not None) else "buffer"
        )
        buffer_cfg = get_buffer_settings(account) if connector == "buffer" else None
        configured_platform = buffer_cfg["channel_platforms"].get(account) if buffer_cfg else "bsky"
        platform = row["platform"] or configured_platform
        with get_db() as conn:
            claimed = conn.execute(
                """UPDATE posts SET status = 'running', error_msg = NULL, platform = ?, connector = ?, attempt_at = ?
                   WHERE id = ? AND status IN ('pending', 'failed')""",
                (platform, connector, datetime.now(TZ).isoformat(timespec="seconds"), post_id),
            ).rowcount
            if not claimed:
                return

        content = row["content"] or ""
        image_path = row["image_path"]
        try:
            if connector == "atproto":
                if bsky_config is None:
                    raise PublishConfigurationError(f"Bluesky 账号 [{account}] 未配置")
                result = await asyncio.to_thread(publish_bluesky_post, bsky_config, content, image_path)
            else:
                if configured_platform and platform != configured_platform:
                    raise PublishConfigurationError(f"账号 [{account}] 的平台已更改，请重新排期")
                result = await asyncio.to_thread(publish_buffer_post, buffer_cfg, account, platform, content, image_path, post_id)
        except BufferUncertain as exc:
            with get_db() as conn:
                conn.execute("UPDATE posts SET status = 'uncertain', error_msg = ? WHERE id = ?",
                             (f"待核对：发送结果未知，将在 Buffer 中查找后再决定 ({str(exc)[:200]})", post_id))
            return
        except Exception as exc:
            error = str(exc)[:500]
            blocked = isinstance(exc, PublishConfigurationError) or (
                connector == "atproto" and ("401" in error or "Authentication" in error)
            )
            retries = row["retry_count"]
            with get_db() as conn:
                if blocked or retries >= 2:
                    conn.execute("UPDATE posts SET status = 'failed', error_msg = ? WHERE id = ?", (error, post_id))
                else:
                    retry_at = (datetime.now(TZ) + timedelta(minutes=5)).isoformat(timespec="seconds")
                    conn.execute(
                        "UPDATE posts SET status = 'pending', retry_count = ?, scheduled_at = ?, error_msg = ? WHERE id = ?",
                        (retries + 1, retry_at, f"自动重试({retries + 1}/2): {error[:220]}", post_id),
                    )
            return

        now = datetime.now(TZ).isoformat(timespec="seconds")
        buffer_id = result.remote_post_id if connector == "buffer" else None
        with get_db() as conn:
            conn.execute(
                """UPDATE posts SET status = 'sent', sent_at = ?, tweet_url = ?,
                   buffer_post_id = ?, remote_post_id = ?, error_msg = NULL WHERE id = ?""",
                (now, result.url, buffer_id, result.remote_post_id, post_id),
            )
            conn.execute(
                """INSERT INTO tweet_analytics (post_id, account, tweet_url, remote_post_id, sha256, file_name,
                   content, sent_at, views, likes, reposts, replies, bookmarks, fetched_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, 0, 0, 0, 0, ?)
                   ON CONFLICT(post_id) DO UPDATE SET tweet_url=excluded.tweet_url,
                       remote_post_id=excluded.remote_post_id, sent_at=excluded.sent_at""",
                (post_id, account, result.url, result.remote_post_id, row["sha256"], row["file_name"], content, now, now),
            )
            auto_link_native_post_id(conn, post_id, row["platform"], result.url)
            if connector == "atproto":
                conn.execute("UPDATE content_deliveries SET published_at = ? WHERE post_id = ?", (now, post_id))


def compute_file_sha256_simple(file_path: Path) -> Optional[str]:
    try:
        if not file_path.is_file():
            return None
        h = hashlib.sha256()
        with file_path.open("rb") as f:
            while True:
                chunk = f.read(4 * 1024 * 1024)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return None


DIRECT_ANALYTICS_PLATFORMS = {"x", "threads"}


def extract_native_post_id(platform: Optional[str], tweet_url: Optional[str]) -> Optional[str]:
    url = (tweet_url or "").strip()
    if not url:
        return None
    if platform == "x" or re.match(r"^https?://(?:www\.)?(?:x\.com|twitter\.com)/", url):
        m = re.fullmatch(r"https?://(?:www\.)?(?:x\.com|twitter\.com)/[^/]+/status/(\d+)(?:[/?#].*)?", url)
        return m.group(1) if m else None
    if platform == "threads":
        m = re.search(r"/(\d{10,32})(?:[/?#].*)?$", url)
        return m.group(1) if m else None
    return None


def auto_link_native_post_id(conn, post_id: int, platform: Optional[str], tweet_url: Optional[str]) -> Optional[str]:
    if platform not in DIRECT_ANALYTICS_PLATFORMS:
        return None
    native_id = extract_native_post_id(platform, tweet_url)
    if not native_id:
        return None
    conn.execute(
        "INSERT OR IGNORE INTO native_post_metrics (post_id, native_id) VALUES (?, ?)",
        (post_id, native_id),
    )
    return native_id
ANALYTICS_FIELDS = ("views", "likes", "reposts", "replies", "bookmarks")
NATIVE_SYNC_LIMIT = 10


def native_metrics_request(host: str, path: str, token: str) -> dict:
    connection = http.client.HTTPSConnection(host, timeout=10)
    try:
        connection.request("GET", path, headers={"Authorization": f"Bearer {token}", "Accept": "application/json"})
        response = connection.getresponse()
        if response.status == 404:
            raise LookupError("未找到原生帖文")
        if response.status != 200:
            raise RuntimeError(f"平台 API 返回 HTTP {response.status}，请检查令牌、权限或帖文 ID")
        return json.loads(response.read(1024 * 1024))
    except (OSError, http.client.HTTPException, ValueError) as error:
        raise RuntimeError("平台数据接口暂时不可用") from error
    finally:
        connection.close()


def fetch_native_post_metrics(platform: str, native_id: str, token: str) -> dict:
    if platform == "x":
        query = urlencode({"tweet.fields": "public_metrics"})
        data = native_metrics_request("api.x.com", f"/2/tweets/{native_id}?{query}", token)
        metrics = (data.get("data") or {}).get("public_metrics")
        fields = dict(zip(ANALYTICS_FIELDS, ("impression_count", "like_count", "retweet_count", "reply_count", "bookmark_count")))
    else:
        query = urlencode({"metric": "views,likes,reposts,replies"})
        data = native_metrics_request("graph.threads.com", f"/v1.0/{native_id}/insights?{query}", token)
        metrics = {
            item["name"]: item["values"][0].get("value")
            for item in data.get("data", []) if item.get("name") and item.get("values")
        }
        fields = {field: field for field in ANALYTICS_FIELDS}
    if not isinstance(metrics, dict) or not metrics:
        raise LookupError("平台暂未返回这条帖文的可读指标")
    return {
        field: metric if type(metric := metrics.get(source)) is int and metric >= 0 else None
        for field, source in fields.items()
    }


def sync_native_analytics(account: str, source) -> dict:
    with get_db() as conn:
        rows = conn.execute(
            """SELECT p.id, n.native_id FROM posts p JOIN native_post_metrics n ON n.post_id = p.id
               WHERE p.account = ? AND p.platform = ? AND p.status = 'sent'
               ORDER BY n.checked_at IS NOT NULL, n.checked_at, p.id DESC LIMIT ?""",
            (account, source["platform"], NATIVE_SYNC_LIMIT),
        ).fetchall()
    if not rows:
        raise HTTPException(status_code=400, detail="请先在数据分析中关联至少一条原生帖文")
    updated = 0
    errors = []
    for row in rows:
        now = datetime.now(TZ).isoformat(timespec="seconds")
        with get_db() as conn:
            marked = conn.execute(
                "UPDATE native_post_metrics SET checked_at = ? WHERE post_id = ? AND native_id = ?",
                (now, row["id"], row["native_id"]),
            ).rowcount
        if not marked:
            continue
        try:
            metrics = fetch_native_post_metrics(source["platform"], row["native_id"], source["access_token"])
        except LookupError as error:
            errors.append(str(error))
            continue
        except RuntimeError as error:
            errors.append(str(error))
            break
        now = datetime.now(TZ).isoformat(timespec="seconds")
        with get_db() as conn:
            updated += conn.execute(
                """UPDATE native_post_metrics SET metrics = ?, fetched_at = ?
                   WHERE post_id = ? AND native_id = ?""",
                (json.dumps(metrics), now, row["id"], row["native_id"]),
            ).rowcount
    if not updated and errors:
        raise HTTPException(status_code=502, detail=errors[0])
    return {"status": "ok", "account": account, "updated": updated, "errors": errors, "source": source["platform"]}


async def sync_account_analytics(account: str):
    acc = safe_account_name(account)
    with get_db() as conn:
        source = conn.execute("SELECT * FROM analytics_sources WHERE account = ?", (acc,)).fetchone()
    if source and get_buffer_settings()["channel_platforms"].get(acc) == source["platform"]:
        if native_analytics_lock.locked():
            raise HTTPException(status_code=409, detail="官方指标同步正在进行，请稍后再试")
        async with native_analytics_lock:
            return await asyncio.to_thread(sync_native_analytics, acc, source)
    bsky_map = get_bsky_accounts()
    if acc in bsky_map:
        cfg = bsky_map[acc]
        def _fetch_bsky_feed():
            import urllib.parse
            sess = bsky_create_session(cfg["handle"], cfg["app_password"], cfg.get("pds_url") or "https://bsky.social")
            pds = sess["_pds_url"]
            qs = urllib.parse.urlencode({"actor": sess["did"], "limit": 50, "filter": "posts_no_replies"})
            return bsky_xrpc_json(f"{pds}/xrpc/app.bsky.feed.getAuthorFeed?{qs}", method="GET", bearer=sess["accessJwt"]), sess.get("handle") or cfg["handle"]

        feed_res, handle = await asyncio.to_thread(_fetch_bsky_feed)
        now_iso = datetime.now(TZ).isoformat(timespec="seconds")
        updated = 0
        with get_db() as conn:
            local_posts = conn.execute(
                "SELECT id, tweet_url, remote_post_id, sha256, file_name, image_path, content, sent_at FROM posts WHERE account = ? AND platform = 'bsky'",
                (acc,),
            ).fetchall()
            by_uri = {r["remote_post_id"]: r for r in local_posts if r["remote_post_id"]}
            for item in feed_res.get("feed") or []:
                if item.get("reason"):
                    continue
                post = item.get("post") or {}
                uri = post.get("uri") or ""
                if not uri:
                    continue
                rkey = uri.split("/")[-1]
                web_url = f"https://bsky.app/profile/{handle}/post/{rkey}"
                rec = post.get("record") or {}
                text = (rec.get("text") or "").strip()
                likes = int(post.get("likeCount") or 0)
                reposts = int(post.get("repostCount") or 0)
                replies = int(post.get("replyCount") or 0)
                bookmarks = int(post.get("quoteCount") or 0)

                matched = by_uri.get(uri)
                if not matched and text:
                    for lp in local_posts:
                        if not lp["remote_post_id"] and (lp["content"] or "").strip() == text:
                            matched = lp
                            break
                if matched:
                    sha = matched["sha256"]
                    fname = matched["file_name"] or (Path(matched["image_path"]).name if matched["image_path"] else None)
                    conn.execute(
                        """INSERT INTO tweet_analytics (post_id, account, tweet_url, remote_post_id, sha256, file_name, content, sent_at, views, likes, reposts, replies, bookmarks, fetched_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)
                           ON CONFLICT(post_id) DO UPDATE SET
                             tweet_url=excluded.tweet_url,
                             remote_post_id=excluded.remote_post_id,
                             sha256=COALESCE(excluded.sha256, tweet_analytics.sha256),
                             file_name=COALESCE(excluded.file_name, tweet_analytics.file_name),
                             likes=excluded.likes,
                             reposts=excluded.reposts,
                             replies=excluded.replies,
                             bookmarks=excluded.bookmarks,
                             fetched_at=excluded.fetched_at""",
                        (matched["id"], acc, web_url, uri, sha, fname, matched["content"], matched["sent_at"] or rec.get("createdAt"), likes, reposts, replies, bookmarks, now_iso),
                    )
                else:
                    cur_row = conn.execute("SELECT id FROM tweet_analytics WHERE tweet_url = ? OR (account = ? AND remote_post_id = ?)", (web_url, acc, uri)).fetchone()
                    if cur_row:
                        conn.execute(
                            "UPDATE tweet_analytics SET likes=?, reposts=?, replies=?, bookmarks=?, fetched_at=? WHERE id=?",
                            (likes, reposts, replies, bookmarks, now_iso, cur_row["id"]),
                        )
                    else:
                        conn.execute(
                            "INSERT INTO tweet_analytics (account, tweet_url, remote_post_id, content, sent_at, views, likes, reposts, replies, bookmarks, fetched_at) VALUES (?, ?, ?, ?, ?, 0, ?, ?, ?, ?, ?)",
                            (acc, web_url, uri, text, rec.get("createdAt"), likes, reposts, replies, bookmarks, now_iso),
                        )
                updated += 1
        return {"status": "ok", "account": acc, "updated": updated}

    bcfg = get_buffer_settings(acc)
    if not bcfg["api_key"] or not bcfg["org_id"]:
        raise HTTPException(status_code=400, detail="请先在「Buffer API 设置」填写 API Key 并同步频道")
    channel_id = bcfg["channel_map"].get(acc)
    platform = bcfg["channel_platforms"].get(acc, "x")
    if not channel_id:
        raise HTTPException(status_code=400, detail=f"账号 [{acc}] 未绑定 Buffer Channel ID")

    query = """
    query GetPostsWithMetrics($orgId: OrganizationId!, $channelIds: [ChannelId!], $after: String) {
      posts(first: 50, after: $after, input: { organizationId: $orgId, filter: { status: [sent], channelIds: $channelIds } }) {
        edges {
          node {
            id
            text
            dueAt
            metrics { type name value unit }
            metricsUpdatedAt
          }
        }
        pageInfo { endCursor hasNextPage }
      }
    }
    """
    all_nodes = []
    after = None
    for _ in range(3):
        data = await asyncio.to_thread(buffer_graphql, query, {"orgId": bcfg["org_id"], "channelIds": [channel_id], "after": after}, bcfg["api_key"])
        posts_conn = data.get("posts") or {}
        for edge in posts_conn.get("edges") or []:
            if edge.get("node"):
                all_nodes.append(edge["node"])
        pi = posts_conn.get("pageInfo") or {}
        if not pi.get("hasNextPage") or not pi.get("endCursor"):
            break
        after = pi["endCursor"]

    now_iso = datetime.now(TZ).isoformat(timespec="seconds")
    updated = 0
    with get_db() as conn:
        local_posts = conn.execute(
            "SELECT id, remote_post_id, sha256, file_name, image_path, content, sent_at, tweet_url FROM posts WHERE account = ? AND platform = ?",
            (acc, platform),
        ).fetchall()
        by_bid = {r["remote_post_id"]: r for r in local_posts if r["remote_post_id"]}

        for node in all_nodes:
            bid = node["id"]
            m_map = {}
            for m in node.get("metrics") or []:
                m_map[(m.get("type") or "").lower()] = int(float(m.get("value") or 0))
            likes = m_map.get("reactions", 0) or m_map.get("likes", 0)
            reposts = m_map.get("reposts", 0) or m_map.get("shares", 0)
            replies = m_map.get("comments", 0) or m_map.get("replies", 0)
            views = m_map.get("impressions", 0) or m_map.get("reach", 0)
            bookmarks = m_map.get("saves", 0) or m_map.get("bookmarks", 0)

            matched = by_bid.get(bid)
            if not matched:
                ntext = (node.get("text") or "").strip()
                if ntext:
                    for lp in local_posts:
                        if not lp["remote_post_id"] and (lp["content"] or "").strip() == ntext:
                            matched = lp
                            break

            if matched:
                sha = matched["sha256"]
                fname = matched["file_name"] or (Path(matched["image_path"]).name if matched["image_path"] else None)
                conn.execute(
                    """INSERT INTO tweet_analytics (post_id, account, remote_post_id, sha256, file_name, content, sent_at, views, likes, reposts, replies, bookmarks, fetched_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                       ON CONFLICT(post_id) DO UPDATE SET
                         remote_post_id=excluded.remote_post_id,
                         sha256=COALESCE(excluded.sha256, tweet_analytics.sha256),
                         file_name=COALESCE(excluded.file_name, tweet_analytics.file_name),
                         views=MAX(tweet_analytics.views, excluded.views),
                         likes=excluded.likes,
                         reposts=excluded.reposts,
                         replies=excluded.replies,
                         bookmarks=excluded.bookmarks,
                         fetched_at=excluded.fetched_at""",
                    (matched["id"], acc, bid, sha, fname, matched["content"], matched["sent_at"] or node.get("dueAt"), views, likes, reposts, replies, bookmarks, now_iso),
                )
                auto_link_native_post_id(conn, matched["id"], platform, matched["tweet_url"])
                updated += 1
            else:
                cur_row = conn.execute("SELECT id FROM tweet_analytics WHERE account = ? AND remote_post_id = ?", (acc, bid)).fetchone()
                if cur_row:
                    conn.execute(
                        "UPDATE tweet_analytics SET views=MAX(views, ?), likes=?, reposts=?, replies=?, bookmarks=?, fetched_at=? WHERE id=?",
                        (views, likes, reposts, replies, bookmarks, now_iso, cur_row["id"]),
                    )
                else:
                    conn.execute(
                        """INSERT INTO tweet_analytics (account, remote_post_id, content, sent_at, views, likes, reposts, replies, bookmarks, fetched_at)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (acc, bid, node.get("text") or "", node.get("dueAt"), views, likes, reposts, replies, bookmarks, now_iso),
                    )
                updated += 1
    return {"status": "ok", "account": acc, "updated": updated}



async def run_watch_rule(rule_id: int, manual: bool = False):
    async with watch_lock:
        with get_db() as conn:
            rule = conn.execute("SELECT * FROM watch_rules WHERE id = ?", (rule_id,)).fetchone()
            if not rule:
                return
            if not manual and not rule["enabled"]:
                return

        account = safe_account_name(rule["account"])
        root_res = NAS_ROOT.resolve()
        folder = (root_res / rule["nas_folder"].strip().lstrip("/")).resolve()
        now_dt = datetime.now(TZ)

        mode = rule["schedule_mode"] if "schedule_mode" in rule.keys() and rule["schedule_mode"] else "interval"
        a_start = rule["active_start"] if "active_start" in rule.keys() and rule["active_start"] else "00:00"
        a_end = rule["active_end"] if "active_end" in rule.keys() and rule["active_end"] else "23:59"
        if not manual and mode == "interval" and not is_in_active_window(now_dt, a_start, a_end):
            aligned = align_to_active_window(now_dt, a_start, a_end)
            with get_db() as conn:
                conn.execute(
                    "UPDATE watch_rules SET next_run_at = ?, last_note = ? WHERE id = ?",
                    (aligned.isoformat(timespec="seconds"), f"休眠时段跳过，顺延至 {aligned.strftime('%m-%d %H:%M')}", rule_id),
                )
            return

        if not folder.is_dir() or (folder != root_res and not folder.is_relative_to(root_res)):
            with get_db() as conn:
                conn.execute("UPDATE watch_rules SET last_note = ? WHERE id = ?", ("NAS 文件夹不存在或无权限", rule_id))
            return

        next_dt = calc_next_watch_run(now_dt, rule)
        tk = ai_takeover_status(account)
        if tk["on"] and not tk["active"]:
            end_takeover(account, "AI 排期已发完")
        if tk["active"] and not manual:
            with get_db() as conn:
                conn.execute(
                    "UPDATE watch_rules SET last_note = ?, next_run_at = ? WHERE id = ?",
                    (f"{now_dt.strftime('%m-%d %H:%M')} AI 排期中，自动取料暂停（AI 排期还剩 {tk['remaining']} 条）",
                     next_dt.isoformat(timespec="seconds"), rule_id))
            return
        category = rule["caption_category"]
        library_caption = None
        cooldown_note = ""
        if category:
            with get_db() as conn:
                picked, cooldown_note = pick_library_caption(conn, account, category, now_dt)
                if picked is None:
                    conn.execute(
                        """UPDATE watch_rules SET last_note = ?, next_run_at = CASE WHEN ? THEN next_run_at ELSE ? END
                           WHERE id = ?""",
                        (f"文案分类「{category}」为空，本次跳过", manual, next_dt.isoformat(timespec="seconds"), rule_id),
                    )
                    return
                library_caption = picked

        found = []
        platform = publishing_platform(account)
        long_dir = resolve_long_video_dir()
        max_video_sec = get_max_video_seconds()
        for root_dir, subdirs, filenames in os.walk(folder):
            subdirs[:] = sorted(d for d in subdirs if not d.startswith((".", "@", "#")) and d != "lost+found"
                                and not (long_dir and (Path(root_dir) / d).resolve() == long_dir))
            for fname in sorted(filenames):
                if fname.startswith((".", "@", "#")):
                    continue
                fp_obj = Path(root_dir) / fname
                suffix = fp_obj.suffix.lower()
                if suffix in MEDIA_EXTS and not buffer_media_error(platform, suffix):
                    found.append(fp_obj)
        candidates = _order_watch_candidates_random(found, folder, rule_id, account)

        chosen = None
        chosen_fp = None
        chosen_dur = None
        skipped_long = []
        for p in candidates:
            rel_path = str(p.relative_to(root_res))
            fp = await asyncio.to_thread(compute_sha256_cached, p, rel_path)
            with get_db() as conn:
                exists = conn.execute(
                    "SELECT 1 FROM used_fingerprints WHERE account = ? AND sha256 = ?",
                    (account, fp),
                ).fetchone()
            if exists:
                continue

            dur = None
            if p.suffix.lower() in VIDEO_EXTS:
                dur = await asyncio.to_thread(get_video_duration, p)
                if dur is not None and dur > max_video_sec:
                    moved_to = None
                    try:
                        moved_to = await asyncio.to_thread(move_long_video, p)
                    except OSError as exc:
                        print(f"[long-video] move failed {rel_path}: {exc}")
                    with get_db() as conn:
                        conn.execute(
                            "INSERT OR IGNORE INTO used_fingerprints (account, sha256, file_name, rel_path, used_at, status, duration_sec) VALUES (?, ?, ?, ?, ?, 'too_long', ?)",
                            (account, fp, p.name, moved_to or rel_path, now_dt.isoformat(timespec="seconds"), round(dur, 1)),
                        )
                    skipped_long.append(f"{p.name}({int(dur//60)}:{int(dur%60):02d}){'→已移走' if moved_to else ''}")
                    continue

            chosen = p
            chosen_fp = fp
            chosen_dur = dur
            break

        skip_msg = f"；跳过超长: {', '.join(skipped_long[:3])}" if skipped_long else ""
        if not chosen:
            msg = f"{now_dt.strftime('%m-%d %H:%M')} 无可用新素材{skip_msg}"
            with get_db() as conn:
                if manual:
                    conn.execute("UPDATE watch_rules SET last_note = ? WHERE id = ?", (msg, rule_id))
                else:
                    conn.execute(
                        "UPDATE watch_rules SET last_note = ?, next_run_at = ? WHERE id = ?",
                        (msg, next_dt.isoformat(timespec="seconds"), rule_id),
                    )
            return

        rel_chosen = str(chosen.relative_to(root_res))
        text = library_caption if library_caption is not None else pick_watch_caption(rule["caption_template"], chosen.stem)

        fire_dt = now_dt
        jm = float(rule["jitter"] or 0)
        if not manual and jm > 0:
            fire_dt = now_dt + timedelta(seconds=random.randint(0, int(jm * 60)))

        del_at = calc_delete_at(fire_dt, float(rule["delete_after_hours"] or 0), float(rule["del_jitter_minutes"] if "del_jitter_minutes" in rule.keys() and rule["del_jitter_minutes"] is not None else 30))

        with get_db() as conn:
            conn.execute(
                "INSERT INTO used_fingerprints (account, sha256, file_name, rel_path, used_at, status, duration_sec) VALUES (?, ?, ?, ?, ?, 'sent', ?)",
                (account, chosen_fp, chosen.name, rel_chosen, now_dt.isoformat(timespec="seconds"), round(chosen_dur, 1) if chosen_dur is not None else None),
            )
            cur = conn.execute(
                "INSERT INTO posts (account, queue_group, content, image_path, sha256, file_name, scheduled_at, delete_at, status, created_at, platform) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (account, (rule["queue_group"] if "queue_group" in rule.keys() and rule["queue_group"] else "默认队列"), text, str(chosen), chosen_fp, chosen.name, fire_dt.isoformat(timespec="seconds"), del_at, now_dt.isoformat(timespec="seconds"), platform),
            )
            note = f"已取: {chosen.name} (指纹 {chosen_fp[:8]}){skip_msg}{('；' + cooldown_note) if cooldown_note else ''}"
            if manual:
                conn.execute("UPDATE watch_rules SET last_note = ? WHERE id = ?", (note, rule_id))
            else:
                conn.execute(
                    "UPDATE watch_rules SET last_note = ?, next_run_at = ? WHERE id = ?",
                    (note, next_dt.isoformat(timespec="seconds"), rule_id),
                )
        if manual:
            asyncio.create_task(publish_post_by_id(cur.lastrowid))


def cleanup_sent_posts(days: Optional[int] = None):
    with get_db() as conn:
        if days is None:
            row = conn.execute("SELECT value FROM settings WHERE key = 'auto_clean_days'").fetchone()
            days = int(row["value"]) if row else -1
        if days < 0:
            return 0
        cutoff = (datetime.now(TZ) - timedelta(days=days)).isoformat(timespec="seconds")
        rows = conn.execute(
            """SELECT id, image_path, screenshot_path FROM posts
               WHERE status IN ('sent', 'deleted_on_x') AND sent_at IS NOT NULL AND sent_at <= ?
               AND NOT EXISTS (
                   SELECT 1 FROM content_deliveries cd
                   WHERE cd.post_id = posts.id AND cd.published_at IS NULL AND posts.connector = 'buffer'
                     AND COALESCE(cd.remote_status, '') <> 'error'
               )""",
            (cutoff,),
        ).fetchall()
        for r in rows:
            if r["image_path"]:
                ip = Path(r["image_path"]).resolve()
                if ip.is_relative_to(UPLOAD_DIR.resolve()) and ip.exists():
                    ip.unlink(missing_ok=True)
            if r["screenshot_path"]:
                (SCREENSHOT_DIR / os.path.basename(r["screenshot_path"])).unlink(missing_ok=True)
            conn.execute("DELETE FROM posts WHERE id = ?", (r["id"],))
        cutoff_ts = (datetime.now(TZ) - timedelta(days=7)).timestamp()
        for sp in SCREENSHOT_DIR.glob("post_*.png"):
            try:
                if sp.stat().st_mtime < cutoff_ts:
                    sp.unlink(missing_ok=True)
            except Exception:
                pass
        return len(rows)


async def check_due_posts():
    cleanup_sent_posts()
    now_iso = datetime.now(TZ).isoformat(timespec="seconds")
    with get_db() as conn:
        due_rules = conn.execute(
            "SELECT id FROM watch_rules WHERE enabled = 1 AND next_run_at <= ? ORDER BY next_run_at ASC",
            (now_iso,),
        ).fetchall()
    for r in due_rules:
        await run_watch_rule(r["id"], manual=False)

    now_iso = datetime.now(TZ).isoformat(timespec="seconds")
    with get_db() as conn:
        due = conn.execute(
            "SELECT id, account FROM posts WHERE status = 'pending' AND scheduled_at <= ? ORDER BY scheduled_at ASC",
            (now_iso,),
        ).fetchall()
    paused = paused_accounts()
    for r in due:
        if paused and (r["account"] or "").strip().lower() in paused:
            continue
        await publish_post_by_id(r["id"])




def release_weekly_posts(now: Optional[datetime] = None):
    now = (now or datetime.now(TZ)).astimezone(TZ)
    today = now.date().isoformat()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        slots = conn.execute(
            """SELECT * FROM weekly_slots
               WHERE weekday = ? AND posting_time = ? AND last_run_date IS NOT ?""",
            (now.weekday(), now.strftime("%H:%M"), today),
        ).fetchall()
        for slot in slots:
            conn.execute("UPDATE weekly_slots SET last_run_date = ? WHERE id = ?", (today, slot["id"]))
            post = conn.execute(
                """SELECT id, scheduled_at, delete_at FROM posts
                   WHERE account = ? AND queue_group = ? AND status = 'weekly'
                   ORDER BY id LIMIT 1""",
                (slot["account"], slot["queue_group"]),
            ).fetchone()
            if post:
                delete_at = None
                if post["delete_at"]:
                    retention = datetime.fromisoformat(post["delete_at"]) - datetime.fromisoformat(post["scheduled_at"])
                    delete_at = (now + retention).isoformat(timespec="seconds")
                conn.execute(
                    "UPDATE posts SET status = 'pending', scheduled_at = ?, delete_at = ? WHERE id = ?",
                    (now.isoformat(timespec="seconds"), delete_at, post["id"]),
                )


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    try:
        (DATA_DIR / ".app-build").write_text(f"{APP_BUILD} {datetime.now(TZ).isoformat(timespec='seconds')}\n", encoding="utf-8")
    except Exception:
        pass
    try:
        migrate_active_hours()
    except Exception as exc:
        print(f"[active hours migrate] {exc}")
    try:
        normalize_account_case()
        latest = list_backups()
        if not latest or (datetime.now(TZ) - parse_iso(latest[0]["at"])) > timedelta(hours=24):
            backup_database("auto")
    except Exception as exc:
        print(f"[startup maintenance] {exc}")
    # weekly_slots disabled
    scheduler.add_job(check_due_posts, "interval", seconds=30, id="check_due", replace_existing=True)
    scheduler.add_job(reconcile_buffer_job, "interval", minutes=2, id="reconcile_buffer", replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(content_confirm_job, "interval", minutes=2, id="content_confirm", replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(content_schedule_job, "interval", seconds=30, id="content_schedule", replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(daily_maintenance, "cron", hour=4, minute=10, id="daily_backup", replace_existing=True)
    scheduler.add_job(periodic_maintenance, "interval", minutes=30, id="normalize_accounts", replace_existing=True)
    scheduler.start()
    yield
    scheduler.shutdown(wait=False)


app = FastAPI(title="AutoSocial", lifespan=lifespan)
ADMIN_USER = os.environ.get("AUTOSOCIAL_ADMIN_USER", "admin")
ADMIN_PASSWORD = os.environ.get("AUTOSOCIAL_ADMIN_PASSWORD", "")
ADMIN_PASSWORD_PATH = DATA_DIR / ".admin-password"
PUBLIC_MEDIA_PATH = re.compile(r"/public-media/[a-f0-9]{32}")


def get_admin_password() -> str:
    try:
        stored = ADMIN_PASSWORD_PATH.read_text(encoding="utf-8").strip()
        if stored:
            return stored
    except FileNotFoundError:
        pass
    except OSError:
        pass
    return ADMIN_PASSWORD


def set_admin_password(password: str) -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=".admin-password-", dir=DATA_DIR)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(password + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp_name, ADMIN_PASSWORD_PATH)
        os.chmod(ADMIN_PASSWORD_PATH, 0o600)
    except Exception:
        try:
            os.unlink(temp_name)
        except OSError:
            pass
        raise


RBAC_MODULES = [
    "overview", "manual", "watch", "text",
    "queue", "history", "accounts", "analytics", "account-mgr", "archived-accounts", "settings", "users",
]
RBAC_MODULE_LABELS = {
    "overview": "概览",
    "manual": "新建发帖",
    "watch": "自动取料",
    "text": "文案库",
    "queue": "发送队列",
    "history": "历史记录",
    "accounts": "账号实况",
    "analytics": "数据分析",
    "account-mgr": "账号管理",
    "archived-accounts": "历史账号",
    "settings": "系统设置",
    "users": "用户管理",
}
RBAC_ROLE_PRESETS = {
    "admin": list(RBAC_MODULES),
    "operator": ["overview", "manual", "watch", "text", "queue", "history", "accounts", "analytics"],
    "viewer": ["overview", "watch", "text", "queue", "history", "accounts", "analytics"],
}
RBAC_ROLE_LABELS = {"admin": "管理员", "operator": "运营", "viewer": "只读"}


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"pbkdf2_sha256$200000${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iters_s, salt_hex, dk_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(iters_s))
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


def normalize_permissions(role: str, perms) -> list[str]:
    if role == "admin":
        return list(RBAC_MODULES)
    if not isinstance(perms, list):
        return list(RBAC_ROLE_PRESETS.get(role, RBAC_ROLE_PRESETS["viewer"]))
    seen = set()
    cleaned = []
    for p in perms:
        if isinstance(p, str) and p in RBAC_MODULES and p not in seen:
            seen.add(p)
            cleaned.append(p)
    return cleaned


def _row_to_user(row) -> dict:
    role = row["role"] if row["role"] in RBAC_ROLE_PRESETS else "viewer"
    try:
        raw_perms = json.loads(row["permissions"] or "[]")
    except Exception:
        raw_perms = []
    perms = normalize_permissions(role, raw_perms)
    return {
        "id": row["id"],
        "username": row["username"],
        "display_name": row["display_name"] or row["username"],
        "role": role,
        "role_label": RBAC_ROLE_LABELS.get(role, role),
        "permissions": perms,
        "enabled": bool(row["enabled"]),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "last_login_at": row["last_login_at"],
        "is_admin": role == "admin",
    }


def sync_admin_user_password(password: str) -> None:
    now_iso = datetime.now(TZ).isoformat(timespec="seconds")
    pw_hash = hash_password(password)
    with get_db() as conn:
        row = conn.execute("SELECT id FROM users WHERE username = ?", (ADMIN_USER,)).fetchone()
        if row:
            conn.execute(
                "UPDATE users SET password_hash = ?, role = 'admin', permissions = ?, enabled = 1, updated_at = ? WHERE id = ?",
                (pw_hash, json.dumps(RBAC_MODULES, ensure_ascii=False), now_iso, row["id"]),
            )
        else:
            conn.execute(
                """INSERT INTO users (username, display_name, password_hash, role, permissions, enabled, created_at, updated_at)
                   VALUES (?, ?, ?, 'admin', ?, 1, ?, ?)""",
                (ADMIN_USER, "系统管理员", pw_hash, json.dumps(RBAC_MODULES, ensure_ascii=False), now_iso, now_iso),
            )
        conn.commit()


def authenticate_user(username: str, password: str) -> Optional[dict]:
    if not username:
        return None
    with get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if row:
            if not row["enabled"]:
                return None
            if verify_password(password, row["password_hash"]):
                user = _row_to_user(row)
                now = datetime.now(TZ)
                should_touch = not row["last_login_at"]
                if not should_touch:
                    try:
                        should_touch = (now - parse_iso(row["last_login_at"])).total_seconds() > 300
                    except Exception:
                        should_touch = True
                if should_touch:
                    conn.execute("UPDATE users SET last_login_at = ? WHERE id = ?", (now.isoformat(timespec="seconds"), row["id"]))
                    conn.commit()
                    user["last_login_at"] = now.isoformat(timespec="seconds")
                return user
            return None

    # Bootstrap default admin user from AUTOSOCIAL_ADMIN_PASSWORD / .admin-password if not in DB yet
    if username == ADMIN_USER:
        admin_password = get_admin_password()
        if admin_password and hmac.compare_digest(password.encode("utf-8"), admin_password.encode("utf-8")):
            sync_admin_user_password(admin_password)
            with get_db() as conn:
                row = conn.execute("SELECT * FROM users WHERE username = ?", (ADMIN_USER,)).fetchone()
                if row and row["enabled"]:
                    return _row_to_user(row)
    return None


def check_route_permission(user: dict, method: str, path: str) -> Optional[str]:
    if user.get("role") == "admin":
        return None
    if not path.startswith("/api/"):
        return None
    if path in {"/api/me", "/api/me/password", "/api/summary"}:
        return None

    is_write = method not in {"GET", "HEAD", "OPTIONS"}
    if user.get("role") == "viewer" and is_write:
        return "只读角色无权执行修改操作"

    perms = set(user.get("permissions") or [])
    if path.startswith("/api/users"):
        return None if ("users" in perms and not is_write) else "仅管理员可管理用户"
    if path == "/api/admin-password":
        return "仅管理员可修改系统管理员密码"
    if (
        path.startswith("/api/buffer-settings")
        or path.startswith("/api/buffer-accounts")
        or path.startswith("/api/analytics/sources")
    ):
        return None if (perms & {"account-mgr", "settings"}) else "当前账号没有「账号管理」权限"
    if (
        path.startswith("/api/system-settings")
        or path == "/api/backups"
        or path.startswith("/api/ai-settings")
        or path.startswith("/api/media-settings")
    ):
        return None if "settings" in perms else "当前账号没有「系统设置」权限"
    if path == "/api/content" or path.startswith("/api/content/"):
        return None if "manual" in perms else "当前账号没有发帖权限"
    if path.startswith("/api/watch-rules") or path.startswith("/api/fingerprints"):
        return None if "watch" in perms else "当前账号没有「自动取料」权限"
    if path.startswith("/api/text-categories") or path.startswith("/api/text-assets"):
        if is_write:
            return None if "text" in perms else "当前账号没有「文案库」写入权限"
        return None if (perms & {"text", "manual", "watch"}) else "当前账号没有「文案库」权限"
    if path.startswith("/api/telegram"):
        return None if (perms & {"manual", "watch", "account-mgr", "telegram"}) else "当前账号没有「Telegram」权限"
    if path.startswith("/api/archived-accounts"):
        return None if (perms & {"account-mgr", "archived-accounts"}) else "当前账号没有「历史账号」权限"
    if path.startswith("/api/accounts/live"):
        return None if "accounts" in perms else "当前账号没有「账号实况」权限"
    if path.startswith("/api/accounts") or path.startswith("/api/bsky-accounts"):
        if is_write:
            return None if (perms & {"account-mgr", "accounts"}) else "当前账号没有「账号管理」权限"
        return None if (perms & {"account-mgr", "accounts", "overview", "manual", "queue", "history", "analytics", "watch"}) else "当前账号没有账号读取权限"
    if path.startswith("/api/history"):
        return None if (perms & {"history", "overview"}) else "当前账号没有「历史记录」权限"
    if (
        path.startswith("/api/queue-groups")
        or path.startswith("/api/weekly-slots")
        or path == "/api/schedule/week"
        or path.startswith("/api/posts")
    ):
        if is_write:
            return None if (perms & {"manual", "queue", "history"}) else "当前账号没有发帖/队列修改权限"
        return None if (perms & {"overview", "manual", "queue", "history", "watch"}) else "当前账号没有队列读取权限"
    if (
        path.startswith("/api/analytics")
        or path.startswith("/api/ai/plan")
        or path.startswith("/api/ai/takeover")
        or path == "/api/planning-suggestions"
    ):
        if is_write:
            if path.startswith("/api/ai/takeover"):
                return None if (perms & {"accounts", "analytics"}) else "当前账号没有接管控制权限"
            return None if "analytics" in perms else "当前账号没有「数据分析」操作权限"
        return None if (perms & {"analytics", "overview", "accounts"}) else "当前账号没有「数据分析」权限"
    if path in {"/api/nas-media", "/api/nas-media/thumb", "/api/nas-media/file", "/api/nas-mkdir"}:
        return None if (perms & {"manual", "watch", "telegram", "settings"}) else "当前账号没有素材库权限"
    return None


@app.middleware("http")
async def protect_admin(request: WebRequest, call_next):
    if request.method in {"GET", "HEAD"} and PUBLIC_MEDIA_PATH.fullmatch(request.scope["path"]):
        return await call_next(request)

    admin_password = get_admin_password()
    with get_db() as conn:
        user_count = conn.execute("SELECT COUNT(*) FROM users WHERE enabled = 1").fetchone()[0]
    if not admin_password and user_count == 0:
        return JSONResponse({"detail": "Set AUTOSOCIAL_ADMIN_PASSWORD to enable administration."}, status_code=503)

    scheme, _, encoded = request.headers.get("authorization", "").partition(" ")
    username, password = "", ""
    if scheme.lower() == "basic":
        try:
            raw = base64.b64decode(encoded, validate=True).decode("utf-8")
            if ":" in raw:
                username, password = raw.split(":", 1)
        except Exception:
            pass

    user = authenticate_user(username, password)
    if not user:
        return JSONResponse(
            {"detail": "Authentication required."},
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="AutoSocial", charset="UTF-8"'},
        )

    if request.method not in {"GET", "HEAD", "OPTIONS"}:
        origin = request.headers.get("origin")
        try:
            origin_host = urlsplit(origin).netloc if origin else None
        except ValueError:
            origin_host = ""
        if request.headers.get("sec-fetch-site") == "cross-site" or (
            origin_host is not None and origin_host != request.headers.get("host")
        ):
            return JSONResponse({"detail": "Cross-origin administration is forbidden."}, status_code=403)

    request.state.user = user
    denied = check_route_permission(user, request.method, request.scope["path"])
    if denied:
        return JSONResponse({"detail": translate_server(denied, request_lang(request))}, status_code=403)

    response = await call_next(request)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.exception_handler(StarletteHTTPException)
async def translated_http_exception(request: WebRequest, exc: StarletteHTTPException):
    """Same response as FastAPI's default handler, with the detail translated."""
    headers = getattr(exc, "headers", None)
    if exc.status_code in (204, 304):
        return JSONResponse(None, status_code=exc.status_code, headers=headers)
    return JSONResponse({"detail": translate_server(exc.detail, request_lang(request))}, status_code=exc.status_code, headers=headers)


@app.api_route("/public-media/{token}", methods=["GET", "HEAD"])
def serve_public_media(token: str):
    if not re.fullmatch(r"[a-f0-9]{32}", token):
        raise HTTPException(status_code=404, detail="媒体链接不存在")
    with get_db() as conn:
        row = conn.execute("SELECT * FROM media_tokens WHERE token = ?", (token,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="媒体链接不存在")
    if parse_iso(row["expires_at"]) <= datetime.now(TZ):
        raise HTTPException(status_code=410, detail="媒体链接已过期")
    fpath = Path(row["file_path"])
    if not fpath.is_file():
        raise HTTPException(status_code=404, detail="文件不存在")
    return FileResponse(
        fpath, media_type=row["mime_type"], filename=fpath.name,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
    )


@app.get("/api/buffer-settings")
def api_get_buffer_settings():
    cfg = get_buffer_settings()
    key = cfg["api_key"]
    masked = (key[:6] + "..." + key[-4:]) if len(key) > 12 else ("***" if key else "")
    return {
        "has_api_key": bool(key),
        "api_key_masked": masked,
        "org_id": cfg["org_id"],
        "public_media_base": cfg["public_media_base"],
        "channel_map": cfg["channel_map"],
        "channel_platforms": cfg["channel_platforms"],
        "channel_owner": cfg["channel_owner"],
        "buffer_accounts": [
            {
                "id": a["id"],
                "label": a.get("label") or a["id"],
                "api_key_masked": _mask_key(a["api_key"]),
                "org_id": a.get("org_id", ""),
                "org_name": a.get("org_name", ""),
                "channels": sorted(n for n, owner in cfg["channel_owner"].items() if owner == a["id"] and n in cfg["channel_map"])
                if a["id"] != "main" else sorted(n for n in cfg["channel_map"] if cfg["channel_owner"].get(n, "main") == "main"),
            }
            for a in cfg["buffer_accounts"]
        ],
    }


def _mask_key(key: str) -> str:
    return (key[:6] + "..." + key[-4:]) if len(key) > 12 else ("***" if key else "")


@app.post("/api/buffer-settings")
def api_save_buffer_settings(payload: dict = Body(...)):
    api_key = payload.get("api_key")
    public_media_base = payload.get("public_media_base")
    channel_map = payload.get("channel_map")
    save_buffer_settings(
        api_key=api_key if api_key is not None and str(api_key).strip() else None,
        public_media_base=public_media_base,
        channel_map=channel_map if isinstance(channel_map, dict) else None,
    )
    return {"status": "ok"}


def fetch_buffer_org_channels(api_key: str):
    try:
        org_data = buffer_graphql("query GetOrganizations { account { organizations { id name } } }", api_key=api_key)
        orgs = (org_data.get("account") or {}).get("organizations") or []
        if not orgs:
            raise HTTPException(status_code=400, detail="这个 Buffer 账号下没有 Organization")
        org = orgs[0]
        ch_data = buffer_graphql(
            "query GetChannels($orgId: OrganizationId!) { channels(input: { organizationId: $orgId }) { id name displayName service type isDisconnected isLocked } }",
            variables={"orgId": org["id"]},
            api_key=api_key,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return org, ch_data.get("channels") or []


def merge_buffer_channels(login_id: str, channels: list, channel_map: dict, owners: dict, platforms: dict) -> list:
    aliases_by_id = {cid: alias for alias, cid in channel_map.items()}
    occupied = {alias.lower() for alias in channel_map} | {alias.lower() for alias in get_bsky_accounts()}
    imported = []
    for channel in channels:
        platform = BUFFER_SERVICE_PLATFORMS.get(channel.get("service"))
        channel_id = channel.get("id")
        if not platform or not channel_id or (platform == "facebook" and channel.get("type") != "page"):
            continue

        alias = aliases_by_id.get(channel_id)
        if alias is None:
            handle = channel.get("name") or channel.get("displayName") or BUFFER_PLATFORM_NAMES[platform]
            base = safe_account_name(handle)
            alias = base if platform == "x" else f"{base}-{platform}"
            if alias.lower() in occupied:
                stem = alias
                number = 2
                while alias.lower() in occupied:
                    alias = f"{stem}-{number}"
                    number += 1
            occupied.add(alias.lower())
            aliases_by_id[channel_id] = alias
            channel_map[alias] = channel_id

        owners.setdefault(alias, login_id)
        platforms[channel_id] = platform
        imported.append(alias)
    return list(dict.fromkeys(imported))


@app.post("/api/buffer-settings/sync-channels")
def api_sync_buffer_channels():
    cfg = get_buffer_settings()
    if not cfg["buffer_accounts"]:
        raise HTTPException(status_code=400, detail="请先保存 Buffer API Key")
    new_map = dict(cfg["channel_map"])
    owners = dict(cfg["channel_owner"])
    platforms = dict(cfg["platform_by_channel"])
    extras = [dict(a) for a in cfg["extra_accounts"]]
    all_channels, results, org_id = [], [], cfg["org_id"]
    for login in cfg["buffer_accounts"]:
        try:
            org, channels = fetch_buffer_org_channels(login["api_key"])
        except HTTPException as exc:
            results.append(f"{login.get('label') or login['id']}：{exc.detail}")
            continue
        names = merge_buffer_channels(login["id"], channels, new_map, owners, platforms)
        all_channels.extend(channels)
        results.append(f"{login.get('label') or login['id']}：{len(names)} 个频道")
        if login["id"] == "main":
            org_id = org["id"]
        else:
            for e in extras:
                if e["id"] == login["id"]:
                    e["org_id"], e["org_name"] = org["id"], org.get("name", "")
    save_buffer_settings(org_id=org_id, channel_map=new_map, channel_owner=owners,
                         platform_by_channel=platforms, extras=extras)
    return {"status": "ok", "org_id": org_id, "channels": all_channels, "channel_map": new_map, "summary": " · ".join(results)}


@app.post("/api/buffer-accounts")
def api_add_buffer_account(payload: dict = Body(...)):
    api_key = str(payload.get("api_key") or "").strip()
    label = str(payload.get("label") or "").strip()[:40]
    if not re.fullmatch(r"[!-~]{10,512}", api_key):
        raise HTTPException(status_code=400, detail="请输入有效的 Buffer API Key")
    cfg = get_buffer_settings()
    if any(a["api_key"] == api_key for a in cfg["buffer_accounts"]):
        raise HTTPException(status_code=400, detail="这个 API Key 已经添加过了")
    org, channels = fetch_buffer_org_channels(api_key)
    if not cfg["buffer_accounts"]:
        # no primary login yet: this one becomes the primary
        login_id = "main"
        extras = [dict(a) for a in cfg["extra_accounts"]]
    else:
        login_id = "b" + uuid.uuid4().hex[:8]
        extras = [dict(a) for a in cfg["extra_accounts"]] + [{
            "id": login_id, "label": label or org.get("name") or login_id,
            "api_key": api_key, "org_id": org["id"], "org_name": org.get("name", ""),
        }]
    new_map = dict(cfg["channel_map"])
    owners = dict(cfg["channel_owner"])
    platforms = dict(cfg["platform_by_channel"])
    names = merge_buffer_channels(login_id, channels, new_map, owners, platforms)
    save_buffer_settings(
        api_key=api_key if login_id == "main" else None,
        org_id=org["id"] if login_id == "main" else None,
        channel_map=new_map, channel_owner=owners, platform_by_channel=platforms, extras=extras,
    )
    return {"status": "ok", "id": login_id, "org_name": org.get("name", ""), "channels": names}


@app.delete("/api/buffer-accounts/{login_id}")
def api_delete_buffer_account(login_id: str):
    cfg = get_buffer_settings()
    if login_id == "main":
        raise HTTPException(status_code=400, detail="主账号不能删除，可以在上方替换它的 API Key")
    extras = [a for a in cfg["extra_accounts"] if a["id"] != login_id]
    if len(extras) == len(cfg["extra_accounts"]):
        raise HTTPException(status_code=404, detail="没有这个 Buffer 账号")
    owners = dict(cfg["channel_owner"])
    new_map = dict(cfg["channel_map"])
    removed = [n for n, o in owners.items() if o == login_id]
    for n in removed:
        owners.pop(n, None)
        new_map.pop(n, None)
    save_buffer_settings(channel_map=new_map, channel_owner=owners, extras=extras)
    return {"status": "deleted", "removed_channels": removed}


@app.get("/health")
def health():
    return {
        "status": "ok",
        "nas_ready": NAS_ROOT.exists(),
        "now": datetime.now(TZ).isoformat(timespec="seconds"),
        "tz": TZ.key,
    }


@app.get("/api/nas-media")
def list_nas_media(subpath: str = ""):
    if not NAS_ROOT.exists():
        raise HTTPException(status_code=404, detail="NAS 素材目录未挂载")
    root_res = NAS_ROOT.resolve()
    rel = subpath.strip().lstrip("/")
    target = (root_res / rel).resolve()
    if target != root_res and not target.is_relative_to(root_res):
        raise HTTPException(status_code=400, detail="非法路径")
    if not target.is_dir():
        raise HTTPException(status_code=404, detail="目录不存在")

    dirs = []
    files = []
    try:
        entries = sorted(target.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
    except PermissionError:
        raise HTTPException(status_code=403, detail="无权限访问该目录")

    for entry in entries:
        name = entry.name
        if name.startswith((".", "@", "#")) or name == "lost+found":
            continue
        if entry.is_dir():
            dirs.append({"name": name, "rel_path": str(entry.relative_to(root_res))})
        elif entry.is_file() and entry.suffix.lower() in MEDIA_EXTS:
            st = entry.stat()
            files.append({
                "name": name,
                "rel_path": str(entry.relative_to(root_res)),
                "size_mb": round(st.st_size / 1024 / 1024, 1),
                "is_video": entry.suffix.lower() in VIDEO_EXTS,
            })

    cur_rel = "" if target == root_res else str(target.relative_to(root_res))
    parent_rel = "" if target == root_res else ("" if target.parent == root_res else str(target.parent.relative_to(root_res)))
    return {"current": cur_rel, "parent": parent_rel, "dirs": dirs, "files": files}


def _resolve_nas_media_file(subpath: str) -> tuple[Path, str]:
    if not NAS_ROOT.exists():
        raise HTTPException(status_code=404, detail="NAS 素材目录未挂载")
    root_res = NAS_ROOT.resolve()
    rel = subpath.strip().lstrip("/")
    if not rel:
        raise HTTPException(status_code=400, detail="缺少文件路径")
    target = (root_res / rel).resolve()
    if target == root_res or not target.is_relative_to(root_res):
        raise HTTPException(status_code=400, detail="非法路径")
    if not target.is_file():
        raise HTTPException(status_code=404, detail="找不到素材文件")
    if target.suffix.lower() not in MEDIA_EXTS:
        raise HTTPException(status_code=400, detail="不支持预览该文件类型")
    return target, str(target.relative_to(root_res))


@app.get("/api/nas-media/thumb")
def nas_media_thumb(subpath: str):
    target, rel = _resolve_nas_media_file(subpath)
    st = target.stat()
    key_raw = f"{rel}|{st.st_mtime_ns}|{st.st_size}".encode("utf-8")
    cache_key = "nas_" + hashlib.sha256(key_raw).hexdigest()[:24]
    return _serve_thumb_for_path(target, cache_key)


@app.get("/api/nas-media/file")
def nas_media_file(subpath: str):
    target, _ = _resolve_nas_media_file(subpath)
    mime, _ = mimetypes.guess_type(str(target))
    return FileResponse(target, media_type=mime or "application/octet-stream")


@app.post("/api/nas-mkdir")
def nas_mkdir(payload: dict = Body(...)):
    root_res = NAS_ROOT.resolve()
    parent = (root_res / str(payload.get("parent") or "").strip().lstrip("/")).resolve()
    if parent != root_res and not parent.is_relative_to(root_res):
        raise HTTPException(status_code=400, detail="非法路径")
    if parent == root_res:
        raise HTTPException(status_code=400, detail="请先进入一个共享文件夹（如 video），不能直接在媒体根目录下新建")
    name = str(payload.get("name") or "").strip()
    if not name or len(name) > 100 or "/" in name or "\\" in name or name.startswith((".", "@", "#")) or name in ("..",):
        raise HTTPException(status_code=400, detail="文件夹名称无效")
    if not parent.is_dir():
        raise HTTPException(status_code=404, detail="上级目录不存在")
    target = parent / name
    if target.exists():
        raise HTTPException(status_code=409, detail="已有同名文件夹")
    try:
        target.mkdir()
    except OSError as exc:
        if exc.errno == 30:
            raise HTTPException(status_code=400, detail="后台目前对 NAS 只有只读权限，需要先重建一次才能新建文件夹")
        raise HTTPException(status_code=400, detail=f"新建失败：{exc}")
    return {"rel_path": str(target.relative_to(root_res))}


@app.get("/api/watch-rules")
def list_watch_rules():
    with get_db() as conn:
        rules = conn.execute("SELECT * FROM watch_rules ORDER BY id DESC").fetchall()
        fp_stats = {}
        for r in conn.execute("SELECT account, status, COUNT(*) as c FROM used_fingerprints GROUP BY account, status").fetchall():
            fp_stats.setdefault(r["account"], {})[r["status"]] = r["c"]
    res = []
    for r in rules:
        d = dict(r)
        st = fp_stats.get(d["account"], {})
        d["used_count"] = st.get("sent", 0)
        d["too_long_count"] = st.get("too_long", 0)
        try:
            d["stock"] = rule_stock(r)
        except Exception:
            d["stock"] = None
        d["ai"] = ai_takeover_status(d["account"])
        res.append(d)
    return res


@app.post("/api/watch-rules")
def create_watch_rule(
    account: str = Form(...),
    nas_folder: str = Form(...),
    caption_template: str = Form(""),
    interval_hours: float = Form(60),
    interval_unit: str = Form("minutes"),
    next_run_at: str = Form(...),
    jitter_minutes: float = Form(3),
    delete_after_hours: float = Form(0),
    del_jitter_minutes: float = Form(30),
    schedule_mode: str = Form("interval"),
    time_slots: str = Form(""),
    active_start: str = Form("08:00"),
    active_end: str = Form("23:30"),
    queue_group: str = Form("默认队列"),
    caption_category: str = Form(""),
):
    acc = safe_account_name(account)
    root_res = NAS_ROOT.resolve()
    rel = nas_folder.strip().lstrip("/")
    folder = (root_res / rel).resolve()
    if not folder.is_dir() or (folder != root_res and not folder.is_relative_to(root_res)):
        raise HTTPException(status_code=400, detail="所选 NAS 文件夹不存在")

    try:
        dt = datetime.fromisoformat(next_run_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
    except ValueError:
        raise HTTPException(status_code=400, detail="起始时间格式无效")

    mode = "slots" if schedule_mode == "slots" else "interval"
    u = interval_unit if interval_unit in ("minutes", "hours", "days", "weeks", "months") else "minutes"
    val = max(1.0, float(interval_hours))
    mult = {"minutes": 1.0, "hours": 60.0, "days": 1440.0, "weeks": 10080.0, "months": 43200.0}[u]
    mins_equiv = val * mult
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        validate_text_category(conn, caption_category)
        cur = conn.execute(
            """INSERT INTO watch_rules (account, nas_folder, caption_template, interval_hours, interval_value, interval_unit, next_run_at, jitter, delete_after_hours, del_jitter_minutes, schedule_mode, time_slots, active_start, active_end, queue_group, caption_category, enabled, created_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
            (acc, rel, caption_template.replace("\r\n", "\n").strip(), mins_equiv, val, u, dt.isoformat(timespec="seconds"), max(0.0, jitter_minutes), max(0.0, delete_after_hours), max(0.0, del_jitter_minutes), mode, time_slots.strip(), *account_window(acc), (queue_group.strip() or "默认队列"), caption_category, datetime.now(TZ).isoformat(timespec="seconds")),
        )
    return {"status": "ok", "id": cur.lastrowid}


@app.put("/api/watch-rules/{rule_id}")
def update_watch_rule(
    rule_id: int,
    account: str = Form(...),
    nas_folder: str = Form(...),
    caption_template: str = Form(""),
    interval_hours: float = Form(60),
    interval_unit: str = Form("minutes"),
    next_run_at: str = Form(...),
    jitter_minutes: float = Form(3),
    delete_after_hours: float = Form(0),
    del_jitter_minutes: float = Form(30),
    schedule_mode: str = Form("interval"),
    time_slots: str = Form(""),
    active_start: str = Form("08:00"),
    active_end: str = Form("23:30"),
    queue_group: str = Form("默认队列"),
    caption_category: Optional[str] = Form(None),
    use_caption_template: bool = Form(False),
):
    acc = safe_account_name(account)
    root_res = NAS_ROOT.resolve()
    rel = nas_folder.strip().lstrip("/")
    folder = (root_res / rel).resolve()
    if not folder.is_dir() or (folder != root_res and not folder.is_relative_to(root_res)):
        raise HTTPException(status_code=400, detail="所选 NAS 文件夹不存在")

    try:
        dt = datetime.fromisoformat(next_run_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
    except ValueError:
        raise HTTPException(status_code=400, detail="时间格式无效")

    mode = "slots" if schedule_mode == "slots" else "interval"
    u = interval_unit if interval_unit in ("minutes", "hours", "days", "weeks", "months") else "minutes"
    val = max(1.0, float(interval_hours))
    mult = {"minutes": 1.0, "hours": 60.0, "days": 1440.0, "weeks": 10080.0, "months": 43200.0}[u]
    mins_equiv = val * mult
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        r = conn.execute("SELECT id FROM watch_rules WHERE id = ?", (rule_id,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="规则不存在")
        if use_caption_template:
            caption_category = ""
        if caption_category is not None:
            validate_text_category(conn, caption_category)
        conn.execute(
            """UPDATE watch_rules
               SET account = ?, nas_folder = ?, caption_template = ?, interval_hours = ?, interval_value = ?, interval_unit = ?, next_run_at = ?, jitter = ?, delete_after_hours = ?, del_jitter_minutes = ?, schedule_mode = ?, time_slots = ?, active_start = ?, active_end = ?, queue_group = ?, caption_category = COALESCE(?, caption_category)
               WHERE id = ?""",
            (acc, rel, caption_template.replace("\r\n", "\n").strip(), mins_equiv, val, u, dt.isoformat(timespec="seconds"), max(0.0, jitter_minutes), max(0.0, delete_after_hours), max(0.0, del_jitter_minutes), mode, time_slots.strip(), *account_window(acc), (queue_group.strip() or "默认队列"), caption_category, rule_id),
        )
    return {"status": "ok"}


@app.post("/api/watch-rules/{rule_id}/toggle")
def toggle_watch_rule(rule_id: int):
    with get_db() as conn:
        r = conn.execute("SELECT enabled FROM watch_rules WHERE id = ?", (rule_id,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="规则不存在")
        new_val = 0 if r["enabled"] else 1
        conn.execute("UPDATE watch_rules SET enabled = ? WHERE id = ?", (new_val, rule_id))
    return {"status": "ok", "enabled": new_val}


@app.post("/api/watch-rules/{rule_id}/run-now")
async def run_watch_now(rule_id: int, background_tasks: BackgroundTasks):
    background_tasks.add_task(run_watch_rule, rule_id, True)
    return {"status": "queued"}


def _order_watch_candidates_random(found: list[Path], folder: Path, rule_id: int, account: str) -> list[Path]:
    seed = f"watch:{rule_id}:{account.lower()}"
    return sorted(
        found,
        key=lambda p: hashlib.sha256(f"{seed}:{p.relative_to(folder)}".encode("utf-8", "ignore")).hexdigest(),
    )


def _collect_watch_candidates(folder: Path, platform: str, long_dir: Optional[Path], rule_id: int = 0, account: str = "") -> list[Path]:
    found = []
    for root_dir, subdirs, filenames in os.walk(folder):
        subdirs[:] = sorted(
            d for d in subdirs
            if not d.startswith((".", "@", "#")) and d != "lost+found"
            and not (long_dir and (Path(root_dir) / d).resolve() == long_dir)
        )
        for fname in sorted(filenames):
            if fname.startswith((".", "@", "#")):
                continue
            fp_obj = Path(root_dir) / fname
            suffix = fp_obj.suffix.lower()
            if suffix in MEDIA_EXTS and not buffer_media_error(platform, suffix):
                found.append(fp_obj)
    return _order_watch_candidates_random(found, folder, rule_id, account)


@app.get("/api/watch-rules/{rule_id}/preview-next")
async def preview_watch_next(rule_id: int, offset: int = 0):
    offset = max(0, int(offset))
    with get_db() as conn:
        rule = conn.execute("SELECT * FROM watch_rules WHERE id = ?", (rule_id,)).fetchone()
        if not rule:
            raise HTTPException(status_code=404, detail="规则不存在")
        account = safe_account_name(rule["account"])
        used_fps = {
            r["sha256"]
            for r in conn.execute("SELECT sha256 FROM used_fingerprints WHERE account = ?", (account,)).fetchall()
        }

    root_res = NAS_ROOT.resolve()
    folder = (root_res / rule["nas_folder"].strip().lstrip("/")).resolve()
    if not folder.is_dir() or (folder != root_res and not folder.is_relative_to(root_res)):
        raise HTTPException(status_code=404, detail="NAS 文件夹不存在或无权限")

    platform = publishing_platform(account)
    long_dir = resolve_long_video_dir()
    max_video_sec = get_max_video_seconds()
    candidates = await asyncio.to_thread(_collect_watch_candidates, folder, platform, long_dir, rule_id, account)

    valid_seen = 0
    picked = None
    has_next = False
    for p in candidates:
        rel_path = str(p.relative_to(root_res))
        fp = await asyncio.to_thread(compute_sha256_cached, p, rel_path)
        if fp in used_fps:
            continue
        is_video = p.suffix.lower() in VIDEO_EXTS
        dur = None
        if is_video:
            dur = await asyncio.to_thread(get_video_duration, p)
            if dur is not None and dur > max_video_sec:
                continue
        if valid_seen == offset:
            st = p.stat()
            picked = {
                "path": p,
                "rel_path": rel_path,
                "file_name": p.name,
                "sha256": fp,
                "size_mb": round(st.st_size / 1024 / 1024, 1),
                "is_video": is_video,
                "duration_sec": round(dur, 1) if dur is not None else None,
            }
            valid_seen += 1
        elif valid_seen == offset + 1:
            has_next = True
            break
        else:
            valid_seen += 1

    if not picked:
        return {
            "rule_id": rule_id,
            "account": account,
            "enabled": bool(rule["enabled"]),
            "offset": offset,
            "has_next": False,
            "candidate": None,
        }

    now_dt = datetime.now(TZ)
    category = rule["caption_category"]
    caption_text = ""
    cooldown_note = ""
    if category:
        with get_db() as conn:
            lib_cap, cooldown_note = pick_library_caption(conn, account, category, now_dt)
        caption_text = lib_cap if lib_cap is not None else ""
    else:
        caption_text = pick_watch_caption(rule["caption_template"], picked["path"].stem)

    return {
        "rule_id": rule_id,
        "account": account,
        "enabled": bool(rule["enabled"]),
        "offset": offset,
        "has_next": has_next,
        "candidate": {
            "rel_path": picked["rel_path"],
            "file_name": picked["file_name"],
            "sha256": picked["sha256"],
            "size_mb": picked["size_mb"],
            "is_video": picked["is_video"],
            "duration_sec": picked["duration_sec"],
            "caption": caption_text,
            "cooldown_note": cooldown_note or "",
        },
    }


@app.post("/api/watch-rules/{rule_id}/send-candidate")
async def send_watch_candidate(rule_id: int, payload: dict = Body(...)):
    rel_in = str(payload.get("rel_path") or "").strip().lstrip("/")
    if not rel_in:
        raise HTTPException(status_code=400, detail="缺少素材路径")
    async with watch_lock:
        with get_db() as conn:
            rule = conn.execute("SELECT * FROM watch_rules WHERE id = ?", (rule_id,)).fetchone()
            if not rule:
                raise HTTPException(status_code=404, detail="规则不存在")

        account = safe_account_name(rule["account"])
        root_res = NAS_ROOT.resolve()
        folder = (root_res / rule["nas_folder"].strip().lstrip("/")).resolve()
        target = (root_res / rel_in).resolve()
        if target == root_res or not target.is_relative_to(folder) or not target.is_file():
            raise HTTPException(status_code=400, detail="素材不在该规则的监听目录内或文件不存在")
        platform = publishing_platform(account)
        suffix = target.suffix.lower()
        if suffix not in MEDIA_EXTS or buffer_media_error(platform, suffix):
            raise HTTPException(status_code=400, detail="当前平台不支持该素材格式")

        rel_chosen = str(target.relative_to(root_res))
        chosen_fp = await asyncio.to_thread(compute_sha256_cached, target, rel_chosen)
        with get_db() as conn:
            exists = conn.execute(
                "SELECT 1 FROM used_fingerprints WHERE account = ? AND sha256 = ?",
                (account, chosen_fp),
            ).fetchone()
        if exists:
            raise HTTPException(status_code=409, detail="该素材已发过，请选择下一个")

        chosen_dur = None
        if suffix in VIDEO_EXTS:
            chosen_dur = await asyncio.to_thread(get_video_duration, target)
            max_video_sec = get_max_video_seconds()
            if chosen_dur is not None and chosen_dur > max_video_sec:
                raise HTTPException(status_code=400, detail=f"视频时长超出上限（{int(max_video_sec)} 秒）")

        now_dt = datetime.now(TZ)
        if "caption" in payload and payload.get("caption") is not None:
            text = str(payload.get("caption")).replace("\r\n", "\n").strip()
        else:
            category = rule["caption_category"]
            if category:
                with get_db() as conn:
                    lib_cap, _ = pick_library_caption(conn, account, category, now_dt)
                text = lib_cap or ""
            else:
                text = pick_watch_caption(rule["caption_template"], target.stem)

        del_at = calc_delete_at(
            now_dt,
            float(rule["delete_after_hours"] or 0),
            float(rule["del_jitter_minutes"] if "del_jitter_minutes" in rule.keys() and rule["del_jitter_minutes"] is not None else 30),
        )
        with get_db() as conn:
            conn.execute(
                "INSERT INTO used_fingerprints (account, sha256, file_name, rel_path, used_at, status, duration_sec) VALUES (?, ?, ?, ?, ?, 'sent', ?)",
                (account, chosen_fp, target.name, rel_chosen, now_dt.isoformat(timespec="seconds"), round(chosen_dur, 1) if chosen_dur is not None else None),
            )
            cur = conn.execute(
                "INSERT INTO posts (account, queue_group, content, image_path, sha256, file_name, scheduled_at, delete_at, status, created_at, platform) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
                (
                    account,
                    (rule["queue_group"] if "queue_group" in rule.keys() and rule["queue_group"] else "默认队列"),
                    text,
                    str(target),
                    chosen_fp,
                    target.name,
                    now_dt.isoformat(timespec="seconds"),
                    del_at,
                    now_dt.isoformat(timespec="seconds"),
                    platform,
                ),
            )
            note = f"手动挑选发送: {target.name} (指纹 {chosen_fp[:8]})"
            conn.execute("UPDATE watch_rules SET last_note = ? WHERE id = ?", (note, rule_id))
            post_id = cur.lastrowid

        asyncio.create_task(publish_post_by_id(post_id))
        return {"status": "queued", "post_id": post_id, "file_name": target.name}


@app.delete("/api/watch-rules/{rule_id}")
def delete_watch_rule(rule_id: int):
    with get_db() as conn:
        conn.execute("DELETE FROM watch_rules WHERE id = ?", (rule_id,))
    return {"status": "deleted"}


@app.get("/api/fingerprints/{account}")
def list_fingerprints(account: str):
    acc = safe_account_name(account)
    with get_db() as conn:
        rows = conn.execute(
            "SELECT file_name, rel_path, sha256, status, duration_sec, used_at FROM used_fingerprints WHERE account = ? ORDER BY id DESC LIMIT 200",
            (acc,),
        ).fetchall()
    return [dict(r) for r in rows]


@app.delete("/api/fingerprints/{account}")
def clear_fingerprints(account: str):
    acc = safe_account_name(account)
    with get_db() as conn:
        conn.execute("DELETE FROM used_fingerprints WHERE account = ?", (acc,))
    return {"status": "cleared"}


@app.get("/api/system-settings")
def get_system_settings():
    return {"caption_cooldown_days": get_caption_cooldown_days(), "backups": list_backups(), "backup_keep": BACKUP_KEEP}


@app.post("/api/system-settings")
def save_system_settings(payload: dict = Body(...)):
    try:
        days = float(payload.get("caption_cooldown_days"))
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="冷却天数须为数字")
    if not 0 <= days <= 365:
        raise HTTPException(status_code=400, detail="冷却天数须在 0–365 之间")
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('caption_cooldown_days', ?)", (f"{days:g}",))
    return get_system_settings()


@app.post("/api/admin-password")
def change_admin_password(payload: dict = Body(...)):
    password = payload.get("new_password")
    if not isinstance(password, str) or len(password) < 12 or len(password) > 1024:
        raise HTTPException(status_code=400, detail="新密码长度须为 12–1024 个字符")
    if password.strip() != password or "\n" in password or "\r" in password:
        raise HTTPException(status_code=400, detail="密码不能包含首尾空格或换行")
    try:
        set_admin_password(password)
        sync_admin_user_password(password)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="无法安全保存新密码") from exc
    return {"status": "updated"}


@app.get("/api/me")
def api_get_me(request: WebRequest):
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    lang = request_lang(request)
    return {
        **user,
        "role_label": translate_server(user.get("role_label"), lang),
        "role_presets": RBAC_ROLE_PRESETS,
        "role_labels": translate_labels(RBAC_ROLE_LABELS, lang),
        "module_labels": translate_labels(RBAC_MODULE_LABELS, lang),
        "modules": RBAC_MODULES,
        "lang": lang,
    }


@app.post("/api/me/password")
def api_change_my_password(request: WebRequest, payload: dict = Body(...)):
    user = getattr(request.state, "user", None)
    if not user:
        raise HTTPException(status_code=401, detail="未登录")
    current_pw = payload.get("current_password") or ""
    new_pw = payload.get("new_password") or ""
    min_len = 12 if user["username"] == ADMIN_USER else 8
    if not isinstance(new_pw, str) or len(new_pw) < min_len or len(new_pw) > 1024:
        raise HTTPException(status_code=400, detail=f"新密码长度须为 {min_len}–1024 个字符")
    if new_pw.strip() != new_pw or "\n" in new_pw or "\r" in new_pw:
        raise HTTPException(status_code=400, detail="密码不能包含首尾空格或换行")
    with get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user["id"],)).fetchone()
        if not row or not verify_password(current_pw, row["password_hash"]):
            raise HTTPException(status_code=400, detail="当前密码不正确")
        now_iso = datetime.now(TZ).isoformat(timespec="seconds")
        conn.execute("UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?", (hash_password(new_pw), now_iso, user["id"]))
        conn.commit()
    if user["username"] == ADMIN_USER:
        set_admin_password(new_pw)
    return {"status": "updated"}


@app.get("/api/users")
def api_list_users(request: WebRequest):
    lang = request_lang(request)
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM users ORDER BY id ASC").fetchall()
    users = []
    for r in rows:
        u = _row_to_user(r)
        u["role_label"] = translate_server(u.get("role_label"), lang)
        users.append(u)
    return {
        "users": users,
        "role_presets": RBAC_ROLE_PRESETS,
        "role_labels": translate_labels(RBAC_ROLE_LABELS, lang),
        "module_labels": translate_labels(RBAC_MODULE_LABELS, lang),
        "modules": RBAC_MODULES,
    }


@app.post("/api/users")
def api_create_user(payload: dict = Body(...)):
    username = (payload.get("username") or "").strip()
    if not re.fullmatch(r"[a-zA-Z0-9_.-]{2,32}", username):
        raise HTTPException(status_code=400, detail="用户名须为 2–32 位字母、数字或 _ . -")
    display_name = (payload.get("display_name") or "").strip() or username
    password = payload.get("password") or ""
    if not isinstance(password, str) or len(password) < 8 or len(password) > 1024:
        raise HTTPException(status_code=400, detail="密码长度须为 8–1024 个字符")
    if password.strip() != password or "\n" in password or "\r" in password:
        raise HTTPException(status_code=400, detail="密码不能包含首尾空格或换行")
    role = (payload.get("role") or "viewer").strip()
    if role not in RBAC_ROLE_PRESETS:
        raise HTTPException(status_code=400, detail="无效的角色类型")
    perms = normalize_permissions(role, payload.get("permissions"))
    enabled = 1 if payload.get("enabled", True) else 0
    now_iso = datetime.now(TZ).isoformat(timespec="seconds")
    with get_db() as conn:
        exists = conn.execute("SELECT id FROM users WHERE LOWER(username) = LOWER(?)", (username,)).fetchone()
        if exists:
            raise HTTPException(status_code=400, detail=f"用户名「{username}」已存在")
        cur = conn.execute(
            """INSERT INTO users (username, display_name, password_hash, role, permissions, enabled, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (username, display_name, hash_password(password), role, json.dumps(perms, ensure_ascii=False), enabled, now_iso, now_iso),
        )
        conn.commit()
        row = conn.execute("SELECT * FROM users WHERE id = ?", (cur.lastrowid,)).fetchone()
    return _row_to_user(row)


@app.put("/api/users/{user_id}")
def api_update_user(user_id: int, request: WebRequest, payload: dict = Body(...)):
    actor = getattr(request.state, "user", None)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="用户不存在")
        role = (payload.get("role") or row["role"]).strip()
        if role not in RBAC_ROLE_PRESETS:
            raise HTTPException(status_code=400, detail="无效的角色类型")
        enabled = 1 if payload.get("enabled", bool(row["enabled"])) else 0
        display_name = (payload.get("display_name") if payload.get("display_name") is not None else row["display_name"]).strip() or row["username"]
        perms = normalize_permissions(role, payload.get("permissions") if "permissions" in payload else json.loads(row["permissions"] or "[]"))

        if actor and actor["id"] == user_id and not enabled:
            raise HTTPException(status_code=400, detail="不能停用当前登录的账号")
        if actor and actor["id"] == user_id and role != "admin":
            raise HTTPException(status_code=400, detail="不能降级当前登录的管理员账号")
        if row["role"] == "admin" and (role != "admin" or not enabled):
            other_admins = conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND enabled = 1 AND id != ?",
                (user_id,),
            ).fetchone()[0]
            if other_admins == 0:
                raise HTTPException(status_code=400, detail="必须至少保留一个启用的管理员账号")

        now_iso = datetime.now(TZ).isoformat(timespec="seconds")
        conn.execute(
            "UPDATE users SET display_name = ?, role = ?, permissions = ?, enabled = ?, updated_at = ? WHERE id = ?",
            (display_name, role, json.dumps(perms, ensure_ascii=False), enabled, now_iso, user_id),
        )
        conn.commit()
        updated = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    return _row_to_user(updated)


@app.post("/api/users/{user_id}/password")
def api_reset_user_password(user_id: int, payload: dict = Body(...)):
    password = payload.get("new_password") or ""
    with get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="用户不存在")
        min_len = 12 if row["username"] == ADMIN_USER else 8
        if not isinstance(password, str) or len(password) < min_len or len(password) > 1024:
            raise HTTPException(status_code=400, detail=f"新密码长度须为 {min_len}–1024 个字符")
        if password.strip() != password or "\n" in password or "\r" in password:
            raise HTTPException(status_code=400, detail="密码不能包含首尾空格或换行")
        now_iso = datetime.now(TZ).isoformat(timespec="seconds")
        conn.execute("UPDATE users SET password_hash = ?, updated_at = ? WHERE id = ?", (hash_password(password), now_iso, user_id))
        conn.commit()
    if row["username"] == ADMIN_USER:
        set_admin_password(password)
    return {"status": "updated"}


@app.delete("/api/users/{user_id}")
def api_delete_user(user_id: int, request: WebRequest):
    actor = getattr(request.state, "user", None)
    with get_db() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="用户不存在")
        if actor and actor["id"] == user_id:
            raise HTTPException(status_code=400, detail="不能删除当前登录的账号")
        if row["username"] == ADMIN_USER:
            raise HTTPException(status_code=400, detail="系统主管理员账号不可删除")
        if row["role"] == "admin" and row["enabled"]:
            other_admins = conn.execute(
                "SELECT COUNT(*) FROM users WHERE role = 'admin' AND enabled = 1 AND id != ?",
                (user_id,),
            ).fetchone()[0]
            if other_admins == 0:
                raise HTTPException(status_code=400, detail="必须至少保留一个启用的管理员账号")
        conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
    return {"status": "deleted"}


@app.post("/api/backups")
def create_backup_now():
    try:
        name = backup_database("manual")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"备份失败：{exc}")
    return {"name": name, "backups": list_backups()}


@app.get("/api/analytics/heatmap")
def analytics_heatmap(account: str = "", days: int = 90):
    now = datetime.now(TZ)
    cutoff = now - timedelta(days=max(1, min(days, 3650)))
    cells = [[{"n": 0, "views": 0, "eng": 0} for _ in range(24)] for _ in range(7)]
    with get_db() as conn:
        rows = conn.execute(
            "SELECT sent_at, views, likes, reposts, replies FROM tweet_analytics WHERE (? = '' OR lower(account) = lower(?))",
            (account, account)).fetchall()
    total = 0
    for r in rows:
        t = parse_iso(r["sent_at"])
        if not t or t < cutoff or t > now:
            continue
        c = cells[t.weekday()][t.hour]
        c["n"] += 1
        c["views"] += r["views"] or 0
        c["eng"] += (r["likes"] or 0) + (r["reposts"] or 0) + (r["replies"] or 0)
        total += 1
    return {"cells": cells, "total": total, "days": days}


@app.get("/api/schedule/week")
def schedule_week(days: int = 7):
    now = datetime.now(TZ)
    end = now + timedelta(days=max(1, min(days, 31)))
    events = []
    with get_db() as conn:
        for p in conn.execute(
            "SELECT id, account, scheduled_at, content, file_name, status, origin, queue_group FROM posts WHERE status IN ('pending', 'running')").fetchall():
            t = parse_iso(p["scheduled_at"])
            if t and t <= end:
                events.append({"kind": "ai" if p["origin"] == "ai_plan" else "post", "account": p["account"], "at": max(t, now).isoformat(timespec="seconds"),
                               "title": (p["content"] or p["file_name"] or "").split("\n")[0][:80], "id": p["id"],
                               "queue_group": p["queue_group"] or "默认队列", "file_name": p["file_name"] or ""})
        rules = conn.execute("SELECT * FROM watch_rules WHERE enabled = 1").fetchall()
    ai_until = {}
    for r in rules:
        st = ai_takeover_status(r["account"])
        if st["active"]:
            ai_until[r["account"]] = parse_iso(st["until"])
    for r in rules:
        t = parse_iso(r["next_run_at"])
        guard = 0
        if r["account"] in ai_until:
            while t and ai_until[r["account"]] and t <= ai_until[r["account"]] and guard < 400:
                nt = calc_next_watch_run(t, r)
                if nt <= t:
                    break
                t, guard = nt, guard + 1
        while t and t <= end and guard < 400:
            if t >= now - timedelta(minutes=1):
                events.append({"kind": "rule", "account": r["account"], "at": t.isoformat(timespec="seconds"),
                               "title": "自动取料：" + (r["nas_folder"] or "").split("/")[-1], "id": r["id"],
                               "queue_group": r["queue_group"] or "默认队列", "file_name": ""})
            nt = calc_next_watch_run(t, r)
            if nt <= t:
                break
            t, guard = nt, guard + 1
    events.sort(key=lambda e: e["at"])
    return {"now": now.isoformat(timespec="seconds"), "days": [(now.date() + timedelta(days=i)).isoformat() for i in range(max(1, min(days, 31)))],
            "accounts": known_account_names(), "events": events}


@app.get("/api/media-settings")
def get_media_settings():
    rel = get_setting("long_video_dir", "")
    with get_db() as conn:
        pending = 0
        for r in conn.execute("SELECT DISTINCT rel_path FROM used_fingerprints WHERE status = 'too_long'"):
            p = NAS_ROOT / r["rel_path"]
            d = resolve_long_video_dir()
            if p.is_file() and not (d and d in p.resolve().parents):
                pending += 1
    return {
        "long_video_dir": rel,
        "max_video_seconds": get_max_video_seconds(),
        "writable": os.access(NAS_ROOT, os.W_OK),
        "pending_long": pending,
    }


@app.post("/api/media-settings")
def save_media_settings(payload: dict = Body(...)):
    rel = str(payload.get("long_video_dir") or "").strip().strip("/")
    if rel and not resolve_long_video_dir(rel):
        raise HTTPException(status_code=400, detail="请选择媒体根目录下的子文件夹")
    try:
        sec = float(payload.get("max_video_seconds") or MAX_VIDEO_SECONDS)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="时长上限须为数字（秒）")
    if not 5 <= sec <= 14400:
        raise HTTPException(status_code=400, detail="时长上限须在 5–14400 秒之间")
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('long_video_dir', ?)", (rel,))
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('max_video_seconds', ?)", (str(sec),))
    return get_media_settings()


@app.post("/api/media-settings/move-existing")
def move_existing_long_videos():
    if not resolve_long_video_dir():
        raise HTTPException(status_code=400, detail="请先设置超长视频文件夹")
    if not os.access(NAS_ROOT, os.W_OK):
        raise HTTPException(status_code=400, detail="媒体目录为只读，移动文件需要读写挂载")
    moved, failed = 0, []
    with get_db() as conn:
        rows = conn.execute("SELECT DISTINCT rel_path FROM used_fingerprints WHERE status = 'too_long'").fetchall()
    for r in rows:
        try:
            new_rel = move_long_video(NAS_ROOT / r["rel_path"])
        except OSError as exc:
            failed.append(f"{r['rel_path']}: {exc}")
            continue
        if new_rel:
            moved += 1
            with get_db() as conn:
                conn.execute("UPDATE used_fingerprints SET rel_path = ? WHERE rel_path = ? AND status = 'too_long'", (new_rel, r["rel_path"]))
    return {"moved": moved, "failed": failed[:10]}


_channel_live_cache = {"at": 0.0, "channels": {}, "errors": {}}


def fetch_channels_live(force: bool = False):
    import time as _time
    if not force and _time.time() - _channel_live_cache["at"] < 120:
        return _channel_live_cache["channels"], _channel_live_cache["errors"]
    bcfg = get_buffer_settings()
    channels, errors = {}, {}
    for login in bcfg["buffer_accounts"]:
        if not login.get("org_id"):
            errors[login["id"]] = "缺少 Organization，请在设置里同步频道"
            continue
        try:
            data = buffer_graphql(
                "query C($orgId: OrganizationId!) { channels(input: { organizationId: $orgId }) "
                "{ id name displayName avatar externalLink service isDisconnected isLocked isQueuePaused timezone } }",
                {"orgId": login["org_id"]}, login["api_key"])
            for ch in data.get("channels") or []:
                channels[ch["id"]] = ch
        except Exception as exc:
            errors[login["id"]] = str(exc)[:200]
    _channel_live_cache.update(at=_time.time(), channels=channels, errors=errors)
    return channels, errors



def normalize_account_tags(raw) -> list[str]:
    if raw is None:
        return []
    if isinstance(raw, str):
        parts = re.split(r"[,，;；\n]+", raw)
    elif isinstance(raw, list):
        parts = [str(x) for x in raw]
    else:
        return []
    out = []
    seen = set()
    for p in parts:
        t = p.strip().lstrip("#").strip()[:24]
        if not t:
            continue
        k = t.lower()
        if k in seen:
            continue
        seen.add(k)
        out.append(t)
        if len(out) >= 10:
            break
    return out


def get_account_tags() -> dict[str, list[str]]:
    raw = get_setting("account_tags", "{}")
    try:
        data = json.loads(raw) if raw else {}
    except Exception:
        data = {}
    if not isinstance(data, dict):
        return {}
    cleaned = {}
    for k, v in data.items():
        tags = normalize_account_tags(v)
        if tags:
            cleaned[str(k)] = tags
    return cleaned


def save_account_tags(mapping: dict[str, list[str]]):
    cleaned = {}
    for k, v in (mapping or {}).items():
        tags = normalize_account_tags(v)
        if tags:
            cleaned[str(k)] = tags
    with get_db() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO settings (key, value) VALUES ('account_tags', ?)",
            (json.dumps(cleaned, ensure_ascii=False),),
        )


@app.put("/api/accounts/{name}/tags")
def api_set_account_tags(name: str, payload: dict = Body(...)):
    raw_name = (name or "").strip()
    if raw_name.startswith("tg:"):
        if not re.fullmatch(r"tg:(?:-?\d+|@[A-Za-z0-9_]{4,})", raw_name):
            raise HTTPException(status_code=400, detail="无效的 Telegram 目标标识")
        key = raw_name
    else:
        key = safe_account_name(raw_name)
    tags = normalize_account_tags(payload.get("tags"))
    tags_map = get_account_tags()
    if tags:
        tags_map[key] = tags
    else:
        tags_map.pop(key, None)
    save_account_tags(tags_map)
    return {"status": "ok", "account": key, "tags": tags}


@app.get("/api/accounts/live")
def accounts_live(refresh: int = 0):
    bcfg = get_buffer_settings()
    tags_map = get_account_tags()
    names = sorted(set(bcfg["channel_map"].keys()), key=str.lower)
    channels, errors = fetch_channels_live(bool(refresh))
    now = datetime.now(TZ)
    iso = lambda dt: dt.isoformat(timespec="seconds")
    today = now.date().isoformat()
    since7, since24 = iso(now - timedelta(days=7)), iso(now - timedelta(hours=24))
    days = [(now.date() - timedelta(days=i)).isoformat() for i in range(13, -1, -1)]
    SENT = "status IN ('sent', 'deleted_on_x')"
    items = []
    with get_db() as conn:
        one = lambda sql, *a: conn.execute(sql, a).fetchone()
        for acc in names:
            st = {r["status"]: r["c"] for r in conn.execute("SELECT status, COUNT(*) c FROM posts WHERE account = ? GROUP BY status", (acc,))}
            last = one(f"SELECT id, content, sent_at, tweet_url, sha256, file_name FROM posts WHERE account = ? AND {SENT} ORDER BY sent_at DESC LIMIT 1", acc)
            last_d = dict(last) if last else None
            if last_d:
                m = one("SELECT views, likes, reposts, replies FROM tweet_analytics WHERE post_id = ?", last_d["id"])
                last_d.update(dict(m) if m else {})
            fail = one("SELECT error_msg, scheduled_at FROM posts WHERE account = ? AND status = 'failed' ORDER BY id DESC LIMIT 1", acc)
            rules = conn.execute("SELECT enabled, next_run_at FROM watch_rules WHERE account = ?", (acc,)).fetchall()
            ana = one("""SELECT COUNT(*) n, COALESCE(SUM(views), 0) views, COALESCE(SUM(likes), 0) likes,
                                COALESCE(SUM(reposts), 0) reposts, COALESCE(SUM(replies), 0) replies, MAX(fetched_at) fetched_at
                         FROM tweet_analytics WHERE lower(account) = lower(?) AND sent_at >= ?""", acc, since7)
            daily = {r["d"]: r["c"] for r in conn.execute(
                f"SELECT substr(sent_at, 1, 10) d, COUNT(*) c FROM posts WHERE account = ? AND {SENT} AND sent_at >= ? GROUP BY d",
                (acc, days[0]))}
            cid = bcfg["channel_map"].get(acc, "")
            owner = bcfg["channel_owner"].get(acc, "main")
            items.append({
                "name": acc,
                "platform": bcfg["channel_platforms"].get(acc, "x"),
                "buffer_channel_id": cid,
                "buffer_account": next((a.get("label") or a["id"] for a in bcfg["buffer_accounts"] if a["id"] == owner), ""),
                "channel": channels.get(cid) if cid else None,
                "buffer_error": errors.get(owner, ""),
                "pending": st.get("pending", 0) + st.get("weekly", 0),
                "failed": st.get("failed", 0),
                "failed_24h": one("SELECT COUNT(*) c FROM posts WHERE account = ? AND status = 'failed' AND scheduled_at >= ?", acc, since24)["c"],
                "last_error": dict(fail) if fail else None,
                "sent_total": st.get("sent", 0) + st.get("deleted_on_x", 0),
                "sent_today": one(f"SELECT COUNT(*) c FROM posts WHERE account = ? AND {SENT} AND substr(sent_at, 1, 10) = ?", acc, today)["c"],
                "sent_24h": one(f"SELECT COUNT(*) c FROM posts WHERE account = ? AND {SENT} AND sent_at >= ?", acc, since24)["c"],
                "sent_7d": one(f"SELECT COUNT(*) c FROM posts WHERE account = ? AND {SENT} AND sent_at >= ?", acc, since7)["c"],
                "next_post_at": (one("SELECT MIN(scheduled_at) t FROM posts WHERE account = ? AND status = 'pending'", acc) or {"t": None})["t"],
                "rules_total": len(rules),
                "rules_enabled": sum(1 for r in rules if r["enabled"]),
                "next_rule_at": min((r["next_run_at"] for r in rules if r["enabled"] and r["next_run_at"]), default=None),
                "ana7": dict(ana),
                "daily": [{"date": d, "count": daily.get(d, 0)} for d in days],
                "last_post": last_d,
                "ai": ai_takeover_status(acc),
                "tags": tags_map.get(acc, []),
            })
    return {"now": iso(now), "checked_at": datetime.fromtimestamp(_channel_live_cache["at"], TZ).isoformat(timespec="seconds"), "accounts": items}


_bsky_profile_cache: dict[str, tuple[float, dict]] = {}
_tg_avatar_miss_cache: dict[str, float] = {}


def _bsky_profile_info(handle: str) -> dict:
    import time as _time
    import urllib.parse as _up
    import urllib.request as _ur
    h = (handle or '').strip().lstrip('@')
    if not h:
        return {'avatar': '', 'display_name': ''}
    now = _time.time()
    cached = _bsky_profile_cache.get(h)
    if cached and now - cached[0] < 21600:
        return cached[1]
    info = {'avatar': '', 'display_name': ''}
    try:
        url = 'https://public.api.bsky.app/xrpc/app.bsky.actor.getProfile?actor=' + _up.quote(h)
        req = _ur.Request(url, headers={'User-Agent': 'AutoSocial/1.0'})
        with _ur.urlopen(req, timeout=4) as resp:
            data = json.loads(resp.read().decode('utf-8', 'ignore'))
            info = {
                'avatar': str(data.get('avatar') or '').strip(),
                'display_name': str(data.get('displayName') or '').strip(),
            }
    except Exception:
        pass
    _bsky_profile_cache[h] = (now, info)
    return info


@app.get('/api/accounts/avatar/tg')
def api_tg_account_avatar(chat_id: str):
    import time as _time
    import urllib.parse as _up
    import urllib.request as _ur
    cid = (chat_id or '').strip()
    if not cid:
        raise HTTPException(status_code=400, detail='missing chat_id')
    cache_file = THUMB_DIR / f'tg_ava_{hashlib.sha256(cid.encode("utf-8")).hexdigest()[:16]}.jpg'
    now = _time.time()
    if cache_file.exists() and now - cache_file.stat().st_mtime < 86400:
        return FileResponse(cache_file, media_type='image/jpeg', headers={'Cache-Control': 'max-age=86400'})
    miss_at = _tg_avatar_miss_cache.get(cid, 0.0)
    if now - miss_at < 600:
        raise HTTPException(status_code=404, detail='no avatar')
    token = get_setting('tg_bot_token', '')
    if not token:
        raise HTTPException(status_code=404, detail='no token')
    try:
        u1 = f'{TG_API}/bot{token}/getChat?chat_id=' + _up.quote(cid)
        with _ur.urlopen(u1, timeout=5) as r1:
            d1 = json.loads(r1.read().decode('utf-8', 'ignore'))
        fid = (((d1.get('result') or {}).get('photo') or {}).get('small_file_id') or '').strip()
        if not fid:
            _tg_avatar_miss_cache[cid] = now
            raise HTTPException(status_code=404, detail='no photo')
        u2 = f'{TG_API}/bot{token}/getFile?file_id=' + _up.quote(fid)
        with _ur.urlopen(u2, timeout=5) as r2:
            d2 = json.loads(r2.read().decode('utf-8', 'ignore'))
        fpath = ((d2.get('result') or {}).get('file_path') or '').strip()
        if not fpath:
            _tg_avatar_miss_cache[cid] = now
            raise HTTPException(status_code=404, detail='no file_path')
        u3 = f'{TG_API}/file/bot{token}/{fpath}'
        with _ur.urlopen(u3, timeout=8) as r3:
            raw = r3.read()
        if not raw:
            raise HTTPException(status_code=404, detail='empty photo')
        THUMB_DIR.mkdir(parents=True, exist_ok=True)
        cache_file.write_bytes(raw)
        return FileResponse(cache_file, media_type='image/jpeg', headers={'Cache-Control': 'max-age=86400'})
    except HTTPException:
        raise
    except Exception:
        _tg_avatar_miss_cache[cid] = now
        raise HTTPException(status_code=404, detail='avatar fetch failed')


@app.get("/api/accounts")
def list_accounts():
    with get_db() as conn:
        counts = {}
        for r in conn.execute("SELECT account, status, COUNT(*) as c FROM posts GROUP BY account, status").fetchall():
            counts.setdefault(r["account"], {})[r["status"]] = r["c"]
    bcfg = get_buffer_settings()
    bsky_map = get_bsky_accounts()
    tags_map = get_account_tags()
    try:
        live_channels, _ = fetch_channels_live(False)
    except Exception:
        live_channels = {}
    all_names = sorted(set(list(bcfg["channel_map"].keys()) + list(bsky_map.keys())))
    items = []
    for acc_name in all_names:
        is_bsky = acc_name in bsky_map
        st_mtime = datetime.now(TZ).timestamp()
        c = counts.get(acc_name, {})
        cid = "" if is_bsky else bcfg["channel_map"].get(acc_name, "")
        ch_live = live_channels.get(cid) if cid else None
        bsky_info = _bsky_profile_info(bsky_map[acc_name]["handle"]) if is_bsky else {}
        avatar_url = bsky_info.get("avatar", "") if is_bsky else ((ch_live or {}).get("avatar") or "")
        display_name = bsky_info.get("display_name", "") if is_bsky else ((ch_live or {}).get("displayName") or "")
        ext_link = "" if is_bsky else ((ch_live or {}).get("externalLink") or "")
        items.append({
            "name": acc_name,
            "display_name": display_name,
            "platform": "bsky" if is_bsky else bcfg["channel_platforms"].get(acc_name, "x"),
            "connector": "atproto" if is_bsky else "buffer",
            "bsky_handle": bsky_map[acc_name]["handle"] if is_bsky else "",
            "bsky_self_label": bsky_map[acc_name].get("self_label", "") if is_bsky else "",
            "buffer_channel_id": cid,
            "buffer_account": "" if is_bsky else next((a.get("label") or a["id"] for a in bcfg["buffer_accounts"] if a["id"] == bcfg["channel_owner"].get(acc_name, "main")), ""),
            "avatar": avatar_url,
            "external_link": ext_link,
            "updated_at": (bsky_map[acc_name].get("updated_at") if is_bsky else datetime.fromtimestamp(st_mtime, TZ).isoformat(timespec="seconds")),
            "pending": c.get("pending", 0),
            "sent": c.get("sent", 0),
            "tags": tags_map.get(acc_name, []),
        })
    return items


@app.get("/api/bsky-accounts")
def api_list_bsky_accounts():
    bsky_map = get_bsky_accounts()
    return [
        {
            "name": k,
            "handle": v.get("handle", ""),
            "pds_url": v.get("pds_url", "https://bsky.social"),
            "did": v.get("did", ""),
            "email_confirmed": v.get("email_confirmed", True),
            "updated_at": v.get("updated_at", ""),
        }
        for k, v in bsky_map.items()
    ]


@app.post("/api/bsky-accounts")
async def api_add_bsky_account(payload: dict = Body(...)):
    raw_name = (payload.get("name") or "").strip()
    handle = (payload.get("handle") or "").strip().lstrip("@")
    app_password = (payload.get("app_password") or "").strip()
    pds_url = (payload.get("pds_url") or "https://bsky.social").strip().rstrip("/")
    if not handle or not app_password:
        raise HTTPException(status_code=400, detail="请填写 Bluesky Handle 和 App Password")
    acc_name = safe_account_name(raw_name or handle.split(".")[0])
    if any(name.lower() == acc_name.lower() for name in get_buffer_settings()["channel_map"]):
        raise HTTPException(status_code=409, detail="该账号别名已用于 Buffer 频道")
    try:
        sess = await asyncio.to_thread(bsky_create_session, handle, app_password, pds_url)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Bluesky 登录验证失败: {e}")

    bsky_map = get_bsky_accounts()
    lbl = (payload.get("self_label") or "").strip().lower()
    if lbl not in ("", "porn", "sexual", "nudity", "graphic-media"):
        lbl = "sexual"
    bsky_map[acc_name] = {
        "platform": "bsky",
        "connector": "atproto",
        "handle": sess.get("handle") or handle,
        "app_password": app_password,
        "pds_url": sess.get("_pds_url") or pds_url,
        "did": sess.get("did") or "",
        "self_label": lbl,
        "email_confirmed": bool(sess.get("emailConfirmed", True)),
        "updated_at": datetime.now(TZ).isoformat(timespec="seconds"),
    }
    save_bsky_accounts(bsky_map)
    return {"status": "ok", "name": acc_name, "handle": bsky_map[acc_name]["handle"], "did": bsky_map[acc_name]["did"]}


@app.post("/api/accounts/{old_name}/rename")
def api_rename_account(old_name: str, payload: dict = Body(...)):
    old_acc = safe_account_name(old_name)
    raw_new = (payload.get("new_name") or "").strip()
    new_acc = re.sub(r"[^a-zA-Z0-9_-]", "", raw_new)
    if not new_acc:
        raise HTTPException(status_code=400, detail="新别名不能为空，且只能包含英文字母、数字、下划线或短横线")
    if new_acc == old_acc:
        return {"status": "ok", "old_name": old_acc, "new_name": new_acc}

    bsky_map = get_bsky_accounts()
    bcfg = get_buffer_settings()
    ch_map = dict(bcfg["channel_map"])
    ch_owner = dict(bcfg.get("channel_owner") or {})

    existing = set(bsky_map.keys()) | set(ch_map.keys())
    if old_acc not in existing:
        raise HTTPException(status_code=404, detail=f"账号 [{old_acc}] 不存在")
    if any(alias != old_acc and alias.lower() == new_acc.lower() for alias in existing):
        raise HTTPException(status_code=400, detail=f"目标别名 [{new_acc}] 已存在，请换一个名称")

    if old_acc in bsky_map:
        bsky_map[new_acc] = bsky_map.pop(old_acc)
        save_bsky_accounts(bsky_map)

    tags_map = get_account_tags()
    if old_acc in tags_map:
        tags_map[new_acc] = tags_map.pop(old_acc)
        save_account_tags(tags_map)

    if old_acc in ch_map:
        ch_map[new_acc] = ch_map.pop(old_acc)
        if old_acc in ch_owner:
            ch_owner[new_acc] = ch_owner.pop(old_acc)
        with get_db() as conn:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('buffer_channel_map', ?)", (json.dumps(ch_map, ensure_ascii=False),))
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('buffer_channel_owner', ?)", (json.dumps(ch_owner, ensure_ascii=False),))

    with get_db() as conn:
        conn.execute("UPDATE analytics_sources SET account = ? WHERE account = ?", (new_acc, old_acc))
        for tbl in ("posts", "watch_rules", "used_fingerprints", "tweet_analytics", "weekly_slots", "planning_samples"):
            try:
                conn.execute(f"UPDATE {tbl} SET account = ? WHERE account = ?", (new_acc, old_acc))
            except Exception:
                pass
    return {"status": "ok", "old_name": old_acc, "new_name": new_acc}


@app.post("/api/bsky-accounts/{name}/label")
def api_update_bsky_label(name: str, payload: dict = Body(...)):
    acc_name = safe_account_name(name)
    bsky_map = get_bsky_accounts()
    if acc_name not in bsky_map:
        raise HTTPException(status_code=404, detail="Bluesky 账号不存在")
    lbl = (payload.get("self_label") or "").strip().lower()
    if lbl not in ("", "porn", "sexual", "nudity", "graphic-media"):
        raise HTTPException(status_code=400, detail="无效的标签类型")
    bsky_map[acc_name]["self_label"] = lbl
    bsky_map[acc_name]["updated_at"] = datetime.now(TZ).isoformat(timespec="seconds")
    save_bsky_accounts(bsky_map)
    return {"status": "ok", "self_label": lbl}


@app.get("/api/archived-accounts")
def list_archived_accounts():
    with get_db() as conn:
        return [dict(row) for row in conn.execute(
            """SELECT a.name, a.platform, a.connector, a.archived_at,
                      (SELECT COUNT(*) FROM posts p WHERE lower(p.account)=lower(a.name)) AS post_count,
                      (SELECT COUNT(*) FROM tweet_analytics t WHERE lower(t.account)=lower(a.name)) AS analytics_count
               FROM archived_accounts a ORDER BY archived_at DESC, name"""
        )]


@app.delete("/api/bsky-accounts/{name}")
def api_delete_bsky_account(name: str):
    acc = safe_account_name(name)
    if acc not in get_bsky_accounts():
        raise HTTPException(status_code=404, detail="Bluesky 账号不存在")
    return delete_account(acc, keep_history=True)


@app.delete("/api/accounts/{name}")
def delete_account(name: str, keep_history: bool = True):
    acc = safe_account_name(name)
    bsky_map = get_bsky_accounts()
    bcfg = get_buffer_settings()
    channels = dict(bcfg["channel_map"])
    owners = dict(bcfg.get("channel_owner") or {})
    with get_db() as conn:
        archived = conn.execute("SELECT platform FROM archived_accounts WHERE lower(name)=lower(?)", (acc,)).fetchone()
    if acc not in bsky_map and acc not in channels and acc not in owners and not archived:
        raise HTTPException(status_code=404, detail="账号不存在")

    platform = "bsky" if acc in bsky_map else bcfg["channel_platforms"].get(acc, archived["platform"] if archived else "x")
    uploaded_paths = []
    screenshot_paths = []
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("UPDATE watch_rules SET enabled=0 WHERE lower(account)=lower(?)", (acc,))
        conn.execute(
            """UPDATE posts SET status='failed', error_msg='账号已移除，取消待发'
               WHERE lower(account)=lower(?) AND status IN ('pending','weekly','running','uncertain')""", (acc,)
        )
        conn.execute("DELETE FROM analytics_sources WHERE lower(account)=lower(?)", (acc,))
        conn.execute("DELETE FROM weekly_slots WHERE lower(account)=lower(?)", (acc,))

        # Remove disconnected destinations from approved drafts so theme scheduling cannot reuse them.
        for draft in conn.execute("SELECT id, body FROM content_drafts").fetchall():
            try:
                body = json.loads(draft["body"])
            except (ValueError, TypeError):
                continue
            targets = body.get("targets") or []
            if not isinstance(targets, list):
                continue
            remaining = [target for target in targets if not isinstance(target, dict) or str(target.get("account") or "").lower() != acc.lower()]
            if len(remaining) != len(targets):
                body["targets"] = remaining
                state = "archived" if not remaining else "returned"
                conn.execute(
                    """UPDATE content_drafts SET body=?, status=?, category_id=CASE WHEN ? THEN NULL ELSE category_id END,
                       version=version+1, review_note='账号已移除' WHERE id=?""",
                    (json.dumps(body, ensure_ascii=False), state, int(not remaining), draft["id"]),
                )

        if keep_history:
            conn.execute(
                "INSERT OR REPLACE INTO archived_accounts(name,platform,connector,archived_at) VALUES(?,?,?,?)",
                (acc, platform, "atproto" if platform == "bsky" else "buffer", datetime.now(TZ).isoformat(timespec="seconds")),
            )
        else:
            post_ids = [r["id"] for r in conn.execute("SELECT id FROM posts WHERE lower(account)=lower(?)", (acc,))]
            analytics_ids = [r["id"] for r in conn.execute("SELECT id FROM tweet_analytics WHERE lower(account)=lower(?)", (acc,))]
            uploaded_paths = [r["image_path"] for r in conn.execute(
                "SELECT DISTINCT image_path FROM posts WHERE lower(account)=lower(?) AND image_path LIKE ?",
                (acc, str(UPLOAD_DIR.resolve()) + "/%"),
            )]
            screenshot_paths = [r["screenshot_path"] for r in conn.execute(
                "SELECT DISTINCT screenshot_path FROM posts WHERE lower(account)=lower(?) AND screenshot_path IS NOT NULL",
                (acc,),
            )]
            if post_ids:
                marks = ",".join("?" for _ in post_ids)
                conn.execute(f"DELETE FROM content_deliveries WHERE post_id IN ({marks})", post_ids)
                conn.execute(f"DELETE FROM native_post_metrics WHERE post_id IN ({marks})", post_ids)
                conn.execute(f"DELETE FROM media_tokens WHERE post_id IN ({marks})", post_ids)
                conn.execute(f"DELETE FROM tweet_analytics WHERE post_id IN ({marks})", post_ids)
            if analytics_ids:
                marks = ",".join("?" for _ in analytics_ids)
                conn.execute(f"DELETE FROM planning_samples WHERE analytics_id IN ({marks})", analytics_ids)
            conn.execute("DELETE FROM posts WHERE lower(account)=lower(?)", (acc,))
            conn.execute("DELETE FROM tweet_analytics WHERE lower(account)=lower(?)", (acc,))
            conn.execute("DELETE FROM used_fingerprints WHERE lower(account)=lower(?)", (acc,))
            conn.execute("DELETE FROM watch_rules WHERE lower(account)=lower(?)", (acc,))
            conn.execute("DELETE FROM archived_accounts WHERE lower(name)=lower(?)", (acc,))

    if acc in bsky_map:
        del bsky_map[acc]
        save_bsky_accounts(bsky_map)
    channels.pop(acc, None)
    owners.pop(acc, None)
    channel_platforms = dict(bcfg.get("platform_by_channel") or {})
    for channel_id in list(channel_platforms):
        if channel_id not in channels.values():
            channel_platforms.pop(channel_id, None)
    save_buffer_settings(channel_map=channels, channel_owner=owners, platform_by_channel=channel_platforms)

    tags = get_account_tags()
    tags.pop(acc, None)
    save_account_tags(tags)
    active = _active_map()
    active = {key: value for key, value in active.items() if key.lower() != acc.lower()}
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES('account_active_hours',?)", (json.dumps(active, ensure_ascii=False),))
        for raw_path in uploaded_paths:
            path = Path(raw_path).resolve()
            if path.is_relative_to(UPLOAD_DIR.resolve()) and not conn.execute(
                "SELECT 1 FROM posts WHERE image_path=? LIMIT 1", (str(path),)
            ).fetchone():
                path.unlink(missing_ok=True)
        for raw_path in screenshot_paths:
            path = (SCREENSHOT_DIR / Path(raw_path).name).resolve()
            if path.is_relative_to(SCREENSHOT_DIR.resolve()):
                path.unlink(missing_ok=True)
    return {"status":"deleted", "history_kept":keep_history, "account":acc}


@app.get("/api/summary")
def get_summary():
    now_dt = datetime.now(TZ)
    today_str = now_dt.strftime("%Y-%m-%d")
    d7_str = (now_dt - timedelta(days=6)).strftime("%Y-%m-%d")
    days_list = [(now_dt - timedelta(days=i)).strftime("%Y-%m-%d") for i in range(6, -1, -1)]

    with get_db() as conn:
        posts = conn.execute("SELECT account, status, sent_at, deleted_at FROM posts").fetchall()
        fps = conn.execute("SELECT account, status, COUNT(*) as c FROM used_fingerprints GROUP BY account, status").fetchall()
        anas = conn.execute("SELECT account, SUM(views) as v, SUM(likes) as l FROM tweet_analytics GROUP BY account").fetchall()

    connected = set(content_accounts())
    acc_names = sorted(connected | {r["account"] or "default" for r in posts})
    by_acc = {
        a: {"account": a, "today_sent": 0, "d7_sent": 0, "total_sent": 0, "pending": 0, "failed": 0, "deleted_on_x": 0, "fp_used": 0, "fp_long": 0, "views": 0, "likes": 0}
        for a in acc_names
    }
    daily_counts = {d: 0 for d in days_list}
    overall = {"today_sent": 0, "d7_sent": 0, "total_sent": 0, "pending": 0, "failed": 0, "deleted_on_x": 0, "fp_used": 0, "fp_long": 0}

    for r in posts:
        a = r["account"] or "default"
        st = r["status"]
        sent_day = (r["sent_at"] or "")[:10]

        if st in ("sent", "deleted_on_x"):
            by_acc[a]["total_sent"] += 1
            overall["total_sent"] += 1
            if sent_day == today_str:
                by_acc[a]["today_sent"] += 1
                overall["today_sent"] += 1
            if sent_day >= d7_str:
                by_acc[a]["d7_sent"] += 1
                overall["d7_sent"] += 1
            if sent_day in daily_counts:
                daily_counts[sent_day] += 1
        if st == "pending":
            by_acc[a]["pending"] += 1
            overall["pending"] += 1
        elif st == "failed":
            by_acc[a]["failed"] += 1
            overall["failed"] += 1
        elif st == "deleted_on_x":
            by_acc[a]["deleted_on_x"] += 1
            overall["deleted_on_x"] += 1

    for r in fps:
        a = r["account"]
        if a not in by_acc:
            continue
        if r["status"] == "too_long":
            by_acc[a]["fp_long"] += r["c"]
            overall["fp_long"] += r["c"]
        else:
            by_acc[a]["fp_used"] += r["c"]
            overall["fp_used"] += r["c"]

    for r in anas:
        a = r["account"]
        if a in by_acc:
            by_acc[a]["views"] = r["v"] or 0
            by_acc[a]["likes"] = r["l"] or 0

    return {
        "overall": overall,
        "by_account": [stats for account, stats in by_acc.items() if account in connected],
        "views": sum(row["v"] or 0 for row in anas),
        "likes": sum(row["l"] or 0 for row in anas),
        "daily": [{"date": d, "count": daily_counts[d]} for d in days_list],
    }


def validate_text_category(conn, category: str):
    if category and not conn.execute("SELECT 1 FROM text_categories WHERE name = ?", (category,)).fetchone():
        raise HTTPException(status_code=400, detail="文案分类不存在")


@app.get("/api/text-categories")
def list_text_categories():
    with get_db() as conn:
        counts = {r["category"]: r["c"] for r in conn.execute(
            "SELECT category, COUNT(*) AS c FROM text_assets WHERE deleted_at IS NULL GROUP BY category")}
        return [{"name": r["name"], "count": counts.get(r["name"], 0)}
                for r in conn.execute("SELECT name FROM text_categories ORDER BY created_at ASC, name ASC")]


def _cat_key(name: str) -> str:
    return re.sub(r"\s+", "", name or "").lower()


def check_similar_category(conn, name: str, ignore: str = ""):
    for r in conn.execute("SELECT name FROM text_categories"):
        if r["name"] != name and r["name"] != ignore and _cat_key(r["name"]) == _cat_key(name):
            raise HTTPException(status_code=409, detail=f"已有几乎同名的分类「{r['name']}」（只差空格或大小写），请直接用它")


@app.post("/api/text-categories")
def create_text_category(payload: dict = Body(...)):
    name = (payload.get("name") or "").strip()[:30]
    if not name:
        raise HTTPException(status_code=400, detail="分类名称不能为空")
    with get_db() as conn:
        check_similar_category(conn, name)
        conn.execute("INSERT OR IGNORE INTO text_categories (name, created_at) VALUES (?, ?)",
                     (name, datetime.now(TZ).isoformat(timespec="seconds")))
    return {"status": "ok", "name": name}


@app.put("/api/text-categories/rename")
def rename_text_category(payload: dict = Body(...)):
    old_name = payload.get("old_name")
    name = payload.get("name")
    if not isinstance(old_name, str) or not old_name:
        raise HTTPException(status_code=400, detail="请选择要重命名的文案分类")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 30:
        raise HTTPException(status_code=400, detail="分类名称须为 1–30 个字符")
    name = name.strip()
    if old_name == name:
        return {"name": name}
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if not conn.execute("SELECT 1 FROM text_categories WHERE name = ?", (old_name,)).fetchone():
            raise HTTPException(status_code=404, detail="原文案分类不存在")
        if conn.execute("SELECT 1 FROM text_categories WHERE name = ?", (name,)).fetchone():
            raise HTTPException(status_code=409, detail="已有同名文案分类")
        check_similar_category(conn, name, ignore=old_name)
        conn.execute("UPDATE text_categories SET name = ? WHERE name = ?", (name, old_name))
        conn.execute("UPDATE text_assets SET category = ? WHERE category = ?", (name, old_name))
        conn.execute("UPDATE watch_rules SET caption_category = ? WHERE caption_category = ?", (name, old_name))
    return {"name": name}


@app.delete("/api/text-categories/{name}")
def delete_text_category(name: str):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM watch_rules WHERE caption_category = ?", (name,)).fetchone():
            raise HTTPException(status_code=409, detail="请先修改使用此文案分类的自动取料规则")
        conn.execute("UPDATE text_assets SET category = '' WHERE category = ?", (name,))
        conn.execute("DELETE FROM text_categories WHERE name = ?", (name,))
    return {"status": "deleted"}


@app.get("/api/text-assets")
def list_text_assets(account: str = "", category: Optional[str] = None):
    with get_db() as conn:
        conn.execute(
            """INSERT OR IGNORE INTO text_assets (content, created_at)
               SELECT text, ? FROM (
                   SELECT trim(replace(content, char(13) || char(10), char(10)), char(9) || char(10) || char(13) || ' ') AS text
                   FROM posts WHERE status IN ('sent', 'deleted_on_x')
                   UNION
                   SELECT trim(replace(content, char(13) || char(10), char(10)), char(9) || char(10) || char(13) || ' ')
                   FROM tweet_analytics
               ) WHERE text <> '' AND NOT EXISTS (
                   SELECT 1 FROM text_asset_versions v WHERE v.content = text
               )""",
            (datetime.now(TZ).isoformat(timespec="seconds"),),
        )
        return [dict(row) for row in conn.execute(
            """
            WITH content_map AS (
                SELECT id AS asset_id, content FROM text_assets
                UNION ALL
                SELECT asset_id, content FROM text_asset_versions
            ), observed_text AS (
                SELECT trim(replace(content, char(13) || char(10), char(10)), char(9) || char(10) || char(13) || ' ') AS text,
                       COUNT(*) AS analyzed, SUM(views) AS views, SUM(likes) AS likes,
                       SUM(reposts) AS reposts, SUM(replies) AS replies, SUM(bookmarks) AS bookmarks,
                       SUM(CASE WHEN EXISTS (SELECT 1 FROM posts p WHERE p.id = a.post_id
                           AND p.status IN ('sent', 'deleted_on_x')) THEN 0 ELSE 1 END) AS archived,
                       MAX(sent_at) AS last_sent_at
                FROM tweet_analytics a WHERE content IS NOT NULL AND (? = '' OR account = ?)
                GROUP BY text
            ), published_text AS (
                SELECT trim(replace(content, char(13) || char(10), char(10)), char(9) || char(10) || char(13) || ' ') AS text,
                       COUNT(*) AS published, MAX(sent_at) AS last_sent_at
                FROM posts WHERE status IN ('sent', 'deleted_on_x') AND (? = '' OR account = ?)
                GROUP BY text
            ), observed AS (
                SELECT m.asset_id, SUM(a.analyzed) AS analyzed, SUM(a.views) AS views, SUM(a.likes) AS likes,
                       SUM(a.reposts) AS reposts, SUM(a.replies) AS replies, SUM(a.bookmarks) AS bookmarks,
                       SUM(a.archived) AS archived, MAX(a.last_sent_at) AS last_sent_at
                FROM observed_text a JOIN content_map m ON m.content = a.text GROUP BY m.asset_id
            ), published AS (
                SELECT m.asset_id, SUM(p.published) AS published, MAX(p.last_sent_at) AS last_sent_at
                FROM published_text p JOIN content_map m ON m.content = p.text GROUP BY m.asset_id
            )
            SELECT t.*, COALESCE(p.published, 0) + COALESCE(a.archived, 0) AS published,
                   COALESCE(a.analyzed, 0) AS analyzed, COALESCE(a.views, 0) AS views,
                   COALESCE(a.likes, 0) AS likes, COALESCE(a.reposts, 0) AS reposts,
                   COALESCE(a.replies, 0) AS replies, COALESCE(a.bookmarks, 0) AS bookmarks,
                   NULLIF(MAX(COALESCE(p.last_sent_at, ''), COALESCE(a.last_sent_at, '')), '') AS last_sent_at
            FROM text_assets t
            LEFT JOIN observed a ON a.asset_id = t.id
            LEFT JOIN published p ON p.asset_id = t.id
            WHERE t.deleted_at IS NULL AND (? IS NULL OR t.category = ?)
            ORDER BY views DESC, analyzed DESC, t.id DESC
            """,
            (account, account, account, account, category, category),
        )]


@app.post("/api/text-assets")
def save_text_asset(content: str = Form(...), category: str = Form("")):
    text = content.replace("\r\n", "\n").strip(" \t\r\n")
    if not text.strip():
        raise HTTPException(status_code=400, detail="请输入文案")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        validate_text_category(conn, category)
        if conn.execute("SELECT 1 FROM text_asset_versions WHERE content = ?", (text,)).fetchone():
            raise HTTPException(status_code=409, detail="这是已有素材的旧文案，请编辑原素材")
        conn.execute(
            """INSERT INTO text_assets (content, category, created_at) VALUES (?, ?, ?)
               ON CONFLICT(content) DO UPDATE SET
                 category = CASE WHEN excluded.category <> '' OR text_assets.deleted_at IS NOT NULL
                                 THEN excluded.category ELSE text_assets.category END,
                 deleted_at = NULL""",
            (text, category, datetime.now(TZ).isoformat(timespec="seconds")),
        )
        asset_id = conn.execute("SELECT id FROM text_assets WHERE content = ?", (text,)).fetchone()["id"]
    return {"id": asset_id}


@app.put("/api/text-assets/{asset_id}")
def edit_text_asset(asset_id: int, content: str = Form(...), category: str = Form("")):
    text = content.replace("\r\n", "\n").strip(" \t\r\n")
    if not text.strip():
        raise HTTPException(status_code=400, detail="请输入文案")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        validate_text_category(conn, category)
        asset = conn.execute(
            "SELECT content FROM text_assets WHERE id = ? AND deleted_at IS NULL", (asset_id,)
        ).fetchone()
        if not asset:
            raise HTTPException(status_code=404, detail="文案不存在或已删除")
        if text != asset["content"]:
            owner = conn.execute(
                "SELECT id FROM text_assets WHERE content = ? UNION SELECT asset_id FROM text_asset_versions WHERE content = ?",
                (text, text),
            ).fetchone()
            if owner and owner[0] != asset_id:
                raise HTTPException(status_code=409, detail="另一条素材已使用这段文案")
            conn.execute("DELETE FROM text_asset_versions WHERE content = ? AND asset_id = ?", (text, asset_id))
            conn.execute("INSERT INTO text_asset_versions (content, asset_id) VALUES (?, ?)", (asset["content"], asset_id))
        conn.execute("UPDATE text_assets SET content = ?, category = ? WHERE id = ?", (text, category, asset_id))
    return {"id": asset_id}


@app.put("/api/text-assets/{asset_id}/category")
def set_text_asset_category(asset_id: int, category: str = Form("")):
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        validate_text_category(conn, category)
        changed = conn.execute("UPDATE text_assets SET category = ? WHERE id = ? AND deleted_at IS NULL", (category, asset_id))
        if not changed.rowcount:
            raise HTTPException(status_code=404, detail="文案不存在")
    return {"status": "ok"}


def _set_asset_content(conn, asset_id: int, text: str):
    asset = conn.execute("SELECT content FROM text_assets WHERE id = ? AND deleted_at IS NULL", (asset_id,)).fetchone()
    if not asset:
        raise ValueError("文案不存在或已删除")
    if text == asset["content"]:
        return False
    owner = conn.execute(
        "SELECT id FROM text_assets WHERE content = ? UNION SELECT asset_id FROM text_asset_versions WHERE content = ?",
        (text, text),
    ).fetchone()
    if owner and owner[0] != asset_id:
        raise ValueError("替换后与另一条已有文案完全相同")
    conn.execute("DELETE FROM text_asset_versions WHERE content = ? AND asset_id = ?", (text, asset_id))
    conn.execute("INSERT INTO text_asset_versions (content, asset_id) VALUES (?, ?)", (asset["content"], asset_id))
    conn.execute("UPDATE text_assets SET content = ? WHERE id = ?", (text, asset_id))
    return True


@app.post("/api/text-assets/batch-update")
def batch_update_text_assets(payload: dict = Body(...)):
    items = payload.get("items")
    if not isinstance(items, list) or not items or len(items) > 2000:
        raise HTTPException(status_code=400, detail="没有要修改的文案")
    updated, errors = 0, []
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        for it in items:
            try:
                aid = int(it.get("id"))
                text = str(it.get("content") or "").replace("\r\n", "\n").strip(" \t\r\n")
                if not text.strip():
                    raise ValueError("替换后文案为空")
                if _set_asset_content(conn, aid, text):
                    updated += 1
            except (ValueError, TypeError, AttributeError) as exc:
                errors.append({"id": it.get("id") if isinstance(it, dict) else None, "error": str(exc)})
    return {"updated": updated, "errors": errors}


def _batch_ids(payload: dict) -> list:
    ids = payload.get("ids")
    if not isinstance(ids, list) or not ids or len(ids) > 5000:
        raise HTTPException(status_code=400, detail="请先勾选文案")
    try:
        return [int(i) for i in ids]
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="文案编号无效")


@app.post("/api/text-assets/batch-category")
def batch_text_category(payload: dict = Body(...)):
    ids = _batch_ids(payload)
    category = str(payload.get("category") or "")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        validate_text_category(conn, category)
        n = conn.executemany("UPDATE text_assets SET category = ? WHERE id = ? AND deleted_at IS NULL",
                             [(category, i) for i in ids]).rowcount
    return {"updated": n}


@app.post("/api/text-assets/batch-delete")
def batch_delete_text_assets(payload: dict = Body(...)):
    ids = _batch_ids(payload)
    now = datetime.now(TZ).isoformat(timespec="seconds")
    with get_db() as conn:
        n = conn.executemany("UPDATE text_assets SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
                             [(now, i) for i in ids]).rowcount
    return {"deleted": n}


@app.delete("/api/text-assets/{asset_id}")
def delete_text_asset(asset_id: int):
    with get_db() as conn:
        changed = conn.execute(
            "UPDATE text_assets SET deleted_at = ? WHERE id = ? AND deleted_at IS NULL",
            (datetime.now(TZ).isoformat(timespec="seconds"), asset_id),
        )
        if not changed.rowcount:
            raise HTTPException(status_code=404, detail="文案不存在或已删除")
    return {"status": "deleted"}


def read_ai_settings():
    try:
        saved = json.loads(AI_SETTINGS_PATH.read_text(encoding="utf-8"))
        if not isinstance(saved, dict):
            raise ValueError("Invalid AI settings")
    except FileNotFoundError:
        saved = {}
    except (OSError, ValueError) as exc:
        raise HTTPException(status_code=500, detail="无法读取 AI 设置") from exc
    return (
        saved.get("provider", "openai"),
        saved.get("api_key") or os.environ.get("OPENAI_API_KEY", ""),
        saved.get("model") or os.environ.get("XBOT_AI_MODEL", ""),
    )


@app.get("/api/ai-settings")
def get_ai_settings():
    provider, key, model = read_ai_settings()
    return {"provider": provider, "key_configured": bool(key), "model": model}


@app.put("/api/ai-settings")
def save_ai_settings(payload: dict = Body(...)):
    provider = payload.get("provider", "openai")
    model = payload.get("model")
    key = payload.get("api_key", "")
    if provider not in ("openai", "gemini"):
        raise HTTPException(status_code=400, detail="请选择有效的 AI 服务")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,120}", model.strip()):
        raise HTTPException(status_code=400, detail="请输入有效的模型名称")
    if not isinstance(key, str) or (key and not re.fullmatch(r"[!-~]{10,512}", key.strip())):
        raise HTTPException(status_code=400, detail="请输入有效的 API 密钥")
    previous_provider, previous_key, _ = read_ai_settings()
    key = key.strip() or (previous_key if provider == previous_provider else "")
    if not key:
        raise HTTPException(status_code=400, detail="请输入 API 密钥")
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=DATA_DIR, prefix=".ai-settings-", delete=False) as file:
            temporary = Path(file.name)
            json.dump({"provider": provider, "api_key": key, "model": model.strip()}, file)
        temporary.replace(AI_SETTINGS_PATH)
    except OSError as exc:
        raise HTTPException(status_code=500, detail="无法保存 AI 设置") from exc
    finally:
        if temporary:
            temporary.unlink(missing_ok=True)
    return {"provider": provider, "key_configured": True, "model": model.strip()}


# gemini-3.8-flash with thinking takes ~50-60 s for a handful of drafts
AI_TIMEOUT_SECONDS = 240


def request_ai(instruction: str, payload: dict, schema: Optional[dict] = None) -> dict:
    provider, key, model = read_ai_settings()
    if not key or not model:
        raise HTTPException(status_code=503, detail="请先在后台的「AI 设置」填写 API 密钥和模型")
    user_text = json.dumps(payload, ensure_ascii=False)
    headers = {"Content-Type": "application/json"}
    if provider == "gemini":
        endpoint = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        headers["x-goog-api-key"] = key
        body = {
            "systemInstruction": {"parts": [{"text": instruction}]},
            "contents": [{"role": "user", "parts": [{"text": user_text}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }
        if schema:
            body["generationConfig"]["responseJsonSchema"] = schema
        if model == "gemini-3.8-flash":
            body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "LOW"}
    else:
        endpoint = "https://api.openai.com/v1/chat/completions"
        headers["Authorization"] = f"Bearer {key}"
        body = {
            "model": model,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": instruction},
                {"role": "user", "content": user_text},
            ],
        }
    request = Request(
        endpoint,
        data=json.dumps(body).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urlopen(request, timeout=AI_TIMEOUT_SECONDS) as response:
            data = json.load(response)
        if provider == "gemini":
            parts = data["candidates"][0]["content"]["parts"]
            result = json.loads("".join(part.get("text", "") for part in parts if not part.get("thought")))
        else:
            result = json.loads(data["choices"][0]["message"]["content"])
        if isinstance(result, dict):
            return result
    except HTTPError as exc:
        if exc.code == 429:
            raise HTTPException(status_code=429, detail="AI 服务已限流或额度不足，请检查用量后再试") from exc
        if exc.code in (401, 403):
            raise HTTPException(status_code=502, detail=f"AI 服务拒绝访问（HTTP {exc.code}），请检查密钥和模型权限") from exc
        if exc.code in (408, 504):
            raise HTTPException(status_code=504, detail="AI 服务响应超时，请减少生成条数后再试") from exc
        raise HTTPException(status_code=502, detail=f"AI 服务返回 HTTP {exc.code}，请检查模型设置或稍后重试") from exc
    except (TimeoutError, URLError) as exc:
        if isinstance(exc, TimeoutError) or isinstance(exc.reason, TimeoutError):
            raise HTTPException(status_code=504, detail="等待 AI 服务响应超时，请减少生成条数后再试") from exc
        raise HTTPException(status_code=502, detail="NAS 无法连接 AI 服务，请检查 DNS 和外网连接") from exc
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
        raise HTTPException(status_code=502, detail="AI 服务未返回可用的 JSON 结果，请重试") from exc
    raise HTTPException(status_code=502, detail="AI 服务未返回可用的 JSON 结果，请重试")


@app.post("/api/text-assets/generate")
def generate_text_assets(topic: str = Form(..., max_length=2000), count: int = Form(..., ge=1, le=20)):
    if not topic.strip():
        raise HTTPException(status_code=400, detail="请输入主题和写作要求")
    result = request_ai(
        '生成可人工审核的 X 推文草稿。只返回 JSON 对象 {"drafts":["..."]}。'
        '按 count 返回彼此不同的独立草稿，跟随主题语言，每条最多 280 字符。'
        '不要声称未经提供的事实，也不要给草稿加编号。',
        {"topic": topic, "count": count},
        schema={
            "type": "object",
            "properties": {"drafts": {"type": "array", "items": {"type": "string"}}},
            "required": ["drafts"],
        },
    )
    drafts = result.get("drafts")
    if not isinstance(drafts, list):
        raise HTTPException(status_code=502, detail="AI 未返回有效草稿")
    # some models return [{"title": ..., "content": ...}] instead of plain strings
    items = []
    for d in drafts:
        if isinstance(d, dict):
            d = d.get("content") or d.get("text") or d.get("draft") or ""
        if isinstance(d, str):
            items.append(d.strip())
    texts = list(dict.fromkeys(t for t in items if 0 < len(t) <= 280))[:count]
    if not texts:
        raise HTTPException(status_code=502, detail="AI 未返回有效草稿（可能都超过 280 字），请重试")
    return {"drafts": texts}


def _clean_text(t) -> str:
    return (t or "").replace("\r\n", "\n").strip()


@app.post("/api/ai/plan")
def ai_plan(payload: dict = Body(...)):
    account = str(payload.get("account") or "").strip()
    if not account:
        raise HTTPException(status_code=400, detail="请选择账号")
    platform = publishing_platform(account)
    days = max(1, min(int(payload.get("days") or 3), 7))
    per_day = max(1, min(int(payload.get("per_day") or 4), 20))
    category = str(payload.get("category") or "")
    mc = payload.get("media_cooldown_days")
    media_cool = max(0, min(int(14 if mc in (None, "") else mc), 365))
    now = datetime.now(TZ)
    start, end = now + timedelta(minutes=10), now + timedelta(days=days)

    with get_db() as conn:
        rows = conn.execute(
            """SELECT sha256, file_name, content, sent_at, views, likes, reposts, replies, bookmarks
               FROM tweet_analytics WHERE lower(account) = lower(?)""", (account,)).fetchall()
        sent_media = conn.execute(
            "SELECT sha256, COALESCE(sent_at, scheduled_at) t FROM posts WHERE account = ? AND sha256 IS NOT NULL", (account,)).fetchall()
        pending = conn.execute(
            "SELECT scheduled_at FROM posts WHERE account = ? AND status IN ('pending', 'running')", (account,)).fetchall()
        rules = conn.execute("SELECT * FROM watch_rules WHERE account = ? AND enabled = 1", (account,)).fetchall()
        cats = conn.execute(
            "SELECT id, content, category, created_at FROM text_assets WHERE deleted_at IS NULL AND (? = '' OR category = ?)",
            (category, category)).fetchall()
        caption_last = caption_last_used(conn, account)
        all_views = {}
        for r in conn.execute("SELECT content, views FROM tweet_analytics"):
            c = _clean_text(r["content"])
            if c:
                v = all_views.setdefault(c, [0, 0])
                v[0] += r["views"] or 0
                v[1] += 1

    # ---- media performance (this account only, to avoid cross-account duplicates) ----
    media, last_media = {}, {}
    for r in sent_media:
        t = parse_iso(r["t"])
        if t and (r["sha256"] not in last_media or t > last_media[r["sha256"]]):
            last_media[r["sha256"]] = t
    hours = [[[0, 0, 0] for _ in range(24)] for _ in range(7)]
    for r in rows:
        t = parse_iso(r["sent_at"])
        views = r["views"] or 0
        eng = (r["likes"] or 0) + (r["reposts"] or 0) + (r["replies"] or 0) + (r["bookmarks"] or 0)
        if t:
            h = hours[t.weekday()][t.hour]
            h[0] += 1; h[1] += views; h[2] += eng
        if r["sha256"]:
            m = media.setdefault(r["sha256"], {"file_name": r["file_name"], "n": 0, "views": 0, "eng": 0, "best": 0, "caption": ""})
            m["n"] += 1; m["views"] += views; m["eng"] += eng
            if views >= m["best"]:
                m["best"], m["caption"] = views, _clean_text(r["content"])
            if t and (r["sha256"] not in last_media or t > last_media[r["sha256"]]):
                last_media[r["sha256"]] = t
    cutoff = now - timedelta(days=media_cool)
    cands = []
    for sha, m in sorted(media.items(), key=lambda kv: -(kv[1]["views"] / max(kv[1]["n"], 1))):
        if last_media.get(sha) and last_media[sha] > cutoff:
            continue
        path = find_media_by_sha(sha)
        if not path or buffer_media_error(platform, path.suffix.lower()):
            continue
        cands.append({"sha": sha, "file_name": m["file_name"] or path.name, "posts": m["n"],
                      "avg_views": round(m["views"] / max(m["n"], 1)), "best_views": m["best"],
                      "engagement_rate": round(m["eng"] / m["views"] * 100, 2) if m["views"] else 0,
                      "last_sent": last_media[sha].strftime("%Y-%m-%d") if last_media.get(sha) else None,
                      "best_caption": m["caption"][:200]})
        if len(cands) >= 30:
            break
    # fresh, never-posted media from this account's auto-fetch folders (same pool auto-fetch draws from)
    root_res = NAS_ROOT.resolve()
    long_dir = resolve_long_video_dir()
    max_sec = get_max_video_seconds()
    with get_db() as conn:
        used = conn.execute("SELECT rel_path, sha256 FROM used_fingerprints WHERE account = ?", (account,)).fetchall()
    used_paths, used_shas = {r["rel_path"] for r in used}, {r["sha256"] for r in used}
    fresh = []
    for rule in rules:
        folder = (root_res / (rule["nas_folder"] or "").strip().lstrip("/")).resolve()
        if not folder.is_dir() or not (folder == root_res or folder.is_relative_to(root_res)):
            continue
        files = []
        for root_dir, subdirs, filenames in os.walk(folder):
            subdirs[:] = sorted(d for d in subdirs if not d.startswith((".", "@", "#")) and d != "lost+found"
                                and not (long_dir and (Path(root_dir) / d).resolve() == long_dir))
            files += [Path(root_dir) / f for f in sorted(filenames)
                      if not f.startswith((".", "@", "#")) and Path(f).suffix.lower() in MEDIA_EXTS]
        for fpath in sorted(files, key=lambda x: str(x).lower()):
            if len(fresh) >= 12:
                break
            rel = str(fpath.relative_to(root_res))
            if rel in used_paths or buffer_media_error(platform, fpath.suffix.lower()):
                continue
            sha = compute_sha256_cached(fpath, rel)
            if sha in used_shas or sha in media or any(f["sha"] == sha for f in fresh):
                continue
            if fpath.suffix.lower() in VIDEO_EXTS:
                dur = get_video_duration(fpath)
                if dur is not None and dur > max_sec:
                    continue
            fresh.append({"sha": sha, "file_name": fpath.name, "posts": 0, "avg_views": 0, "best_views": 0,
                          "engagement_rate": 0, "last_sent": None, "best_caption": "", "fresh": True})
    cands += fresh
    if not cands:
        raise HTTPException(status_code=400, detail="没有可用的素材：以前发过的都在冷却期内，取料文件夹里也没有新素材")
    # ---- material score (0-100): avg views 60%, engagement rate 30%, time since last send 10%.
    # Fresh media never posted before gets a neutral 50 so it can still be explored.
    hist = [c for c in cands if not c.get("fresh")]
    max_av = max([c["avg_views"] for c in hist] or [0]) or 1
    max_er = max([c["engagement_rate"] for c in hist] or [0]) or 1
    for c in cands:
        if c.get("fresh"):
            c["score"] = 50.0
            continue
        days_since = (now - last_media[c["sha"]]).days if last_media.get(c["sha"]) else media_cool
        recency = min(days_since / max(media_cool * 2, 1), 1.0)
        c["score"] = round(100 * (0.6 * c["avg_views"] / max_av + 0.3 * c["engagement_rate"] / max_er + 0.1 * recency), 1)
    cands.sort(key=lambda c: -c["score"])

    # ---- caption candidates (respect caption cooldown) ----
    cool = get_caption_cooldown_days()
    cap_cut = now - timedelta(days=cool)
    caps = []
    for r in cats:
        c = _clean_text(r["content"])
        if cool and caption_last.get(c) and caption_last[c] > cap_cut:
            continue
        v = all_views.get(c, [0, 0])
        caps.append({"id": r["id"], "text": c, "category": r["category"], "past_views": v[0], "past_posts": v[1]})
    caps.sort(key=lambda x: (-x["past_views"], -x["id"]))
    caps = caps[:25] + sorted([c for c in caps[25:] if not c["past_posts"]], key=lambda x: -x["id"])[:15]

    time_stats = []
    wd = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
    for d in range(7):
        for h in range(24):
            n, v, e = hours[d][h]
            if n:
                time_stats.append({"weekday": wd[d], "hour": h, "posts": n, "avg_views": round(v / n), "engagement_rate": round(e / v * 100, 2) if v else 0})
    busy = []
    for r in pending:
        t = parse_iso(r["scheduled_at"])
        if t and start <= t <= end:
            busy.append(t.strftime("%Y-%m-%d %H:%M") + " 已排期推文")
    for r in rules:
        t = parse_iso(r["next_run_at"]); guard = 0
        while t and t <= end and guard < 300:
            if t >= start:
                busy.append(t.strftime("%Y-%m-%d %H:%M") + " 自动取料")
            nt = calc_next_watch_run(t, r)
            if nt <= t:
                break
            t, guard = nt, guard + 1

    media_list = [{"media_id": i, "type": "新素材（从没发过，无历史数据）" if c.get("fresh") else "发过的素材（有历史数据）",
                   **{k: v for k, v in c.items() if k not in ("sha", "fresh")}} for i, c in enumerate(cands)]
    total = days * per_day
    result = request_ai(
        "你是社交媒体运营分析师。根据这个账号的历史数据，找出表现最好的素材和发帖时间，然后安排未来的发帖排期。"
        "只返回 JSON。要求："
        f"1) 在 {start.strftime('%Y-%m-%d %H:%M')} 到 {end.strftime('%Y-%m-%d %H:%M')}（{TZ.key} 时区）之间安排大约 {total} 条，每天约 {per_day} 条；"
        "2) 时间优先放在历史平均浏览和互动率高的星期/小时，同一天两条至少间隔 60 分钟，并尽量避开 busy 列表里已有的时间前后 30 分钟；"
        "3) media_id 只能从 media 列表里选，同一个素材在这次排期里最多用一次；发过的素材优先选平均浏览和互动率高的，新素材可以穿插使用，让账号保持新鲜感；"
        "4) caption_id 从 captions 列表里选与素材匹配的文案，同一条文案最多用一次；新素材必须选 captions 里的文案；发过的素材如果没有合适的文案，填 -1 表示沿用它以前表现最好的文案；"
        "5) reason 用一句中文说明为什么选这个时间和素材；summary 用 3～5 句中文总结这个账号的最佳素材特征和最佳时段；"
        "6) 时间格式 YYYY-MM-DD HH:MM。",
        {"account": account, "platform": platform, "now": now.strftime("%Y-%m-%d %H:%M %A"), "time_stats": time_stats[:168],
         "media": media_list, "captions": [{k: c[k] for k in ("id", "text", "past_views", "past_posts")} for c in caps],
         "busy": busy[:200]},
        schema={
            "type": "object",
            "properties": {
                "summary": {"type": "string"},
                "best_times": {"type": "array", "items": {"type": "string"}},
                "items": {"type": "array", "items": {"type": "object", "properties": {
                    "at": {"type": "string"}, "media_id": {"type": "integer"},
                    "caption_id": {"type": "integer"}, "reason": {"type": "string"}},
                    "required": ["at", "media_id", "caption_id", "reason"]}},
            },
            "required": ["summary", "items"],
        },
    )
    cap_by_id = {c["id"]: c for c in caps}
    out, used_media, used_caps, warnings = [], set(), set(), []
    # daily cap counts posts already pending for this account, so the cap covers the whole queue
    day_count, placed = {}, []  # placed: (datetime, caption category) for items accepted so far
    for r in pending:
        pt = parse_iso(r["scheduled_at"])
        if pt:
            day_count[pt.astimezone(TZ).date()] = day_count.get(pt.astimezone(TZ).date(), 0) + 1
    ITEM_GAP = timedelta(minutes=60)       # any two posts from this account at least 60 min apart
    CAT_GAP = timedelta(hours=3)           # same caption category at least 3 h apart
    for it in result.get("items") or []:
        if not isinstance(it, dict):
            continue
        try:
            mid = int(it.get("media_id"))
            t = datetime.strptime(str(it.get("at")).strip()[:16].replace("T", " "), "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
        except (TypeError, ValueError):
            continue
        if not 0 <= mid < len(cands) or mid in used_media:
            continue
        if t < start:
            t = start
        if t > end + timedelta(hours=1):
            continue
        cid = it.get("caption_id")
        try:
            cid = int(cid)
        except (TypeError, ValueError):
            cid = -1
        if day_count.get(t.date(), 0) >= per_day:
            warnings.append(f"{t.strftime('%m-%d %H:%M')} 超过每天 {per_day} 条上限，已跳过")
            continue
        if any(abs(t - pt) < ITEM_GAP for pt, _ in placed):
            warnings.append(f"{t.strftime('%m-%d %H:%M')} 与已排的发帖间隔不足 60 分钟，已跳过")
            continue
        cat_pre = cap_by_id[cid]["category"] if cid in cap_by_id and cid not in used_caps else ""
        if cat_pre and any(pc == cat_pre and abs(t - pt) < CAT_GAP for pt, pc in placed):
            warnings.append(f"{t.strftime('%m-%d %H:%M')} 同类文案间隔不足 3 小时，已跳过")
            continue
        if cid in cap_by_id and cid not in used_caps:
            caption, used_caps = cap_by_id[cid]["text"], used_caps | {cid}
            cap_src = "文案库"
        elif cands[mid]["best_caption"]:
            caption, cap_src = cands[mid]["best_caption"], "沿用原文案"
        else:
            spare = next((c for c in caps if c["id"] not in used_caps), None)
            caption, cap_src = (spare["text"], "文案库") if spare else ("", "无文案")
            if spare:
                used_caps = used_caps | {spare["id"]}
        used_media.add(mid)
        day_count[t.date()] = day_count.get(t.date(), 0) + 1
        placed.append((t, cap_by_id[cid]["category"] if cid in cap_by_id and cap_src == "文案库" else ""))
        c = cands[mid]
        out.append({"at": t.isoformat(timespec="minutes"), "sha": c["sha"], "file_name": c["file_name"],
                    "avg_views": c["avg_views"], "engagement_rate": c["engagement_rate"], "last_sent": c["last_sent"], "fresh": bool(c.get("fresh")), "score": c["score"],
                    "content": caption, "caption_source": cap_src, "reason": str(it.get("reason") or "")[:200]})
    out.sort(key=lambda x: x["at"])
    if not out:
        raise HTTPException(status_code=502, detail="AI 没有给出可用的排期，请重试")
    return {"summary": str(result.get("summary") or ""), "best_times": [str(x) for x in (result.get("best_times") or [])][:6],
            "items": out, "media_pool": len(cands), "caption_pool": len(caps), "warnings": warnings[:30]}


@app.post("/api/ai/plan/apply")
def ai_plan_apply(payload: dict = Body(...)):
    acc = safe_account_name(str(payload.get("account") or ""))
    grp = str(payload.get("queue_group") or "AI 排期").strip()[:30] or "AI 排期"
    items = payload.get("items")
    if not isinstance(items, list) or not items:
        raise HTTPException(status_code=400, detail="没有要加入的排期")
    jitter = max(0.0, min(float(payload.get("jitter_minutes") or 0), 60))
    platform = publishing_platform(acc)
    takeover = bool(payload.get("takeover", True))
    now = datetime.now(TZ)
    added, errors = 0, []
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO queue_groups (name, created_at) VALUES (?, ?)", (grp, now.isoformat(timespec="seconds")))
        for it in items:
            sha = str(it.get("sha") or "")
            path = find_media_by_sha(sha)
            if not path:
                errors.append(f"{it.get('file_name') or sha[:8]}：素材文件找不到")
                continue
            media_error = buffer_media_error(platform, path.suffix.lower())
            if media_error:
                errors.append(f"{path.name}：{media_error}")
                continue
            t = parse_iso(it.get("at"))
            if not t or t < now:
                errors.append(f"{path.name}：时间无效或已过去")
                continue
            if jitter:
                t += timedelta(seconds=random.randint(0, int(jitter * 60)))
            conn.execute(
                "INSERT INTO posts (account, queue_group, content, image_path, sha256, file_name, scheduled_at, status, created_at, origin, platform) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, 'ai_plan', ?)",
                (acc, grp, _clean_text(it.get("content")), str(path), sha, path.name, t.isoformat(timespec="seconds"), now.isoformat(timespec="seconds"), platform))
            rel = str(path.resolve().relative_to(NAS_ROOT.resolve())) if path.resolve().is_relative_to(NAS_ROOT.resolve()) else path.name
            conn.execute(
                "INSERT OR IGNORE INTO used_fingerprints (account, sha256, file_name, rel_path, used_at, status) VALUES (?, ?, ?, ?, ?, 'sent')",
                (acc, sha, path.name, rel, now.isoformat(timespec="seconds")))
            added += 1
    if added and takeover:
        d = _takeover_map()
        d[acc] = {"on": True, "since": now.isoformat(timespec="seconds")}
        _save_takeover(d)
    return {"added": added, "errors": errors, "queue_group": grp, "takeover": ai_takeover_status(acc)}


@app.post("/api/ai/takeover/{account}/end")
def ai_takeover_end(account: str):
    end_takeover(account, "手动恢复自动取料")
    return ai_takeover_status(account)


@app.post("/api/ai/takeover/{account}/start")
def ai_takeover_start(account: str):
    d = _takeover_map()
    d[account] = {"on": True, "since": datetime.now(TZ).isoformat(timespec="seconds")}
    _save_takeover(d)
    st = ai_takeover_status(account)
    if not st["active"]:
        end_takeover(account, "没有待发的 AI 排期")
        raise HTTPException(status_code=400, detail="这个账号没有待发的 AI 排期")
    return st


@app.get("/api/planning-suggestions")
def planning_suggestions(account: str, queue_group: str, explain: bool = False):
    with get_db() as conn:
        removed_texts = {row["content"] for row in conn.execute(
            "SELECT content FROM text_assets WHERE deleted_at IS NOT NULL UNION SELECT content FROM text_asset_versions"
        )}
        rows = conn.execute(
            """SELECT a.sha256, a.file_name, a.content, a.sent_at,
                      COALESCE(s.observed_at, a.fetched_at) AS fetched_at,
                      COALESCE(s.views, a.views) AS views,
                      COALESCE(s.interactions, a.likes + a.reposts + a.replies + a.bookmarks) AS interactions
               FROM tweet_analytics a
               LEFT JOIN posts p ON p.id = a.post_id
               LEFT JOIN planning_samples s ON s.analytics_id = a.id
               WHERE a.account = ? AND (? = '' OR p.queue_group = ?)
               AND COALESCE(s.views, a.views) > 0""",
            (account, queue_group, queue_group),
        ).fetchall()
    buckets = {"times": {}, "media": {}, "texts": {}}
    for row in rows:
        try:
            sent = datetime.fromisoformat(row["sent_at"]).astimezone(TZ)
            observed = datetime.fromisoformat(row["fetched_at"]).astimezone(TZ)
        except (ValueError, TypeError):
            continue
        if not timedelta(hours=24) <= observed - sent <= timedelta(hours=72):
            continue
        score = min(1, row["interactions"] / (row["views"] + 100))
        text = (row["content"] or "").replace("\r\n", "\n").strip(" \t\r\n")
        keys = {"times": (sent.weekday(), sent.hour // 2 * 2), "media": row["sha256"],
                "texts": text if text not in removed_texts else None}
        for kind, key in keys.items():
            if not key:
                continue
            item = buckets[kind].setdefault(key, {"score": 0, "samples": 0, "label": key})
            item["score"] += score
            item["samples"] += 1
            if kind == "media":
                item["file_name"] = row["file_name"]
    rankings = {}
    for kind, entries in buckets.items():
        accepted = [dict(item, score=round(item["score"] / item["samples"], 4))
                    for item in entries.values() if item["samples"] >= (3 if kind == "times" else 1)]
        rankings[kind] = sorted(accepted, key=lambda item: (item["score"], item["samples"]), reverse=True)[:5]
    if explain and any(rankings.values()):
        evidence = {kind: [{"id": i + 1, "score": item["score"], "samples": item["samples"],
                            **({"slot": item["label"]} if kind == "times" else {})}
                           for i, item in enumerate(items)] for kind, items in rankings.items()}
        result = request_ai(
            '用简体中文解释这些排期排名，返回 JSON {"summary":"..."}。'
            '素材只按编号引用，不推断素材内容或因果；区分低样本试发和稳定结论。',
            evidence,
        )
        if isinstance(result.get("summary"), str):
            rankings["summary"] = result["summary"][:1200]
    return rankings


@app.get("/api/analytics/sources")
def analytics_sources():
    accounts = get_buffer_settings()["channel_platforms"]
    with get_db() as conn:
        connected = {r["account"]: r["platform"] for r in conn.execute("SELECT account, platform FROM analytics_sources")}
    return [
        {"account": account, "platform": platform, "connected": connected.get(account) == platform}
        for account, platform in sorted(accounts.items()) if platform in DIRECT_ANALYTICS_PLATFORMS
    ]


@app.put("/api/analytics/sources/{account}")
def save_analytics_source(account: str, payload: dict = Body(...)):
    acc = safe_account_name(account)
    platform = get_buffer_settings()["channel_platforms"].get(acc)
    if platform not in DIRECT_ANALYTICS_PLATFORMS:
        raise HTTPException(status_code=400, detail="该账号暂不支持官方指标直连")
    token = str(payload.get("access_token") or "").strip()
    if not re.fullmatch(r"[!-~]{10,4096}", token):
        raise HTTPException(status_code=400, detail="请填写有效的访问令牌")
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO analytics_sources VALUES (?, ?, ?)", (acc, platform, token))
    return {"account": acc, "platform": platform, "connected": True}


@app.delete("/api/analytics/sources/{account}")
def remove_analytics_source(account: str):
    with get_db() as conn:
        conn.execute("DELETE FROM analytics_sources WHERE account = ?", (safe_account_name(account),))
    return {"status": "disconnected"}


@app.put("/api/analytics/posts/{post_id}/native-id")
def link_native_analytics_post(post_id: int, payload: dict = Body(...)):
    value = str(payload.get("native_id") or "").strip()
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT account, platform, status FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not row or row["status"] != "sent":
            raise HTTPException(status_code=404, detail="找不到已发送的帖文")
        platform = row["platform"]
        if platform not in DIRECT_ANALYTICS_PLATFORMS:
            raise HTTPException(status_code=400, detail="该平台暂不支持关联原生帖文")
        if platform == "x":
            url = re.fullmatch(r"https://(?:www\.)?(?:x\.com|twitter\.com)/[^/]+/status/(\d+)(?:[/?#].*)?", value)
            if url:
                value = url.group(1)
        if not re.fullmatch(r"[0-9]{1,32}", value):
            raise HTTPException(status_code=400, detail="请填写平台原生帖文 ID" if platform == "threads" else "请填写 X 帖文链接或数字 ID")
        conn.execute(
            """INSERT INTO native_post_metrics (post_id, native_id) VALUES (?, ?)
               ON CONFLICT(post_id) DO UPDATE SET native_id = excluded.native_id, metrics = NULL, fetched_at = NULL, checked_at = NULL
               WHERE native_post_metrics.native_id != excluded.native_id""",
            (post_id, value),
        )
    return {"native_id": value}


@app.get("/api/analytics")
def get_analytics(account: str = ""):
    query = """SELECT a.*, COALESCE(p.platform, CASE WHEN a.remote_post_id LIKE 'at://%' THEN 'bsky' END) AS platform,
                      n.native_id, n.metrics AS native_metrics, n.fetched_at AS native_fetched_at
               FROM tweet_analytics a LEFT JOIN posts p ON p.id = a.post_id
               LEFT JOIN native_post_metrics n ON n.post_id = a.post_id"""
    with get_db() as conn:
        rows = conn.execute(
            query + (" WHERE a.account = ?" if account else ""),
            (safe_account_name(account),) if account else (),
        ).fetchall()
    results = []
    for raw in rows:
        row = dict(raw)
        native = row.pop("native_metrics")
        native_time = row.pop("native_fetched_at")
        row["metrics_source"] = "bluesky" if row["platform"] == "bsky" else "buffer"
        if row["platform"] == "bsky":
            # The author feed does not report impressions or bookmarks.
            row["views"] = None
            row["bookmarks"] = None
        if native is not None:
            row.update(json.loads(native))
            row["metrics_source"] = row["platform"]
            row["fetched_at"] = native_time
        elif not row["remote_post_id"] or (row["fetched_at"] == row["sent_at"] and not any(row[name] for name in ANALYTICS_FIELDS)):
            row.update(dict.fromkeys(ANALYTICS_FIELDS))
            row["metrics_source"] = None
            row["fetched_at"] = None
        results.append(row)
    return sorted(results, key=lambda row: (
        sum((row[field] or 0) * weight for field, weight in zip(ANALYTICS_FIELDS, (0.01, 3, 4, 3, 2))),
        row["id"],
    ), reverse=True)


def find_media_by_sha(sha: str) -> Optional[Path]:
    if not re.fullmatch(r"[0-9a-f]{64}", sha or ""):
        return None
    roots = [NAS_ROOT.resolve(), UPLOAD_DIR.resolve()]

    def ok(p: Path) -> bool:
        try:
            rp = p.resolve()
        except OSError:
            return False
        return rp.is_file() and any(rp.is_relative_to(r) for r in roots)

    with get_db() as conn:
        for r in conn.execute("SELECT image_path FROM posts WHERE sha256 = ? AND image_path IS NOT NULL ORDER BY id DESC LIMIT 5", (sha,)).fetchall():
            if r["image_path"] and ok(Path(r["image_path"])):
                return Path(r["image_path"]).resolve()
        rels = [r["rel_path"] for r in conn.execute("SELECT rel_path FROM used_fingerprints WHERE sha256 = ? ORDER BY id DESC LIMIT 5", (sha,)).fetchall()]
        rels += [r["rel_path"] for r in conn.execute("SELECT rel_path FROM fp_cache WHERE sha256 = ? LIMIT 5", (sha,)).fetchall()]
    for rel in rels:
        if rel:
            cand = NAS_ROOT.resolve() / rel.lstrip("/")
            if ok(cand):
                return cand.resolve()
    return None


def _serve_thumb_for_path(src: Path, cache_key: str) -> FileResponse:
    safe_key = re.sub(r"[^a-zA-Z0-9_-]", "_", cache_key)
    thumb = THUMB_DIR / f"{safe_key}.jpg"
    if not thumb.exists():
        is_video = src.suffix.lower() in VIDEO_EXTS
        tmp = THUMB_DIR / f".{safe_key}.{uuid.uuid4().hex[:6]}.jpg"
        for seek in (["-ss", "1"] if is_video else []), []:
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", *seek, "-i", str(src), "-frames:v", "1",
                     "-vf", "scale=320:320:force_original_aspect_ratio=increase,crop=320:320", "-q:v", "4", str(tmp)],
                    capture_output=True, timeout=25,
                )
            except Exception:
                pass
            if tmp.exists() and tmp.stat().st_size > 0:
                tmp.replace(thumb)
                break
        tmp.unlink(missing_ok=True)
        if not thumb.exists():
            raise HTTPException(status_code=404, detail="无法生成预览")
    return FileResponse(thumb, media_type="image/jpeg", headers={"Cache-Control": "max-age=604800"})


def _resolve_post_media(post_id: int) -> tuple[Path, str]:
    with get_db() as conn:
        row = conn.execute("SELECT sha256, image_path FROM posts WHERE id = ?", (post_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="记录不存在")
    sha = (row["sha256"] or "").strip()
    if sha:
        src = find_media_by_sha(sha)
        if src and src.is_file():
            return src, sha
    img_path = (row["image_path"] or "").strip()
    if img_path:
        p = Path(img_path)
        if p.is_file():
            return p, sha or f"post_{post_id}_{int(p.stat().st_mtime)}"
    raise HTTPException(status_code=404, detail="找不到素材文件")


@app.get("/api/media/{sha}/thumb")
def media_thumb(sha: str):
    thumb = THUMB_DIR / f"{sha}.jpg"
    if thumb.exists():
        return FileResponse(thumb, media_type="image/jpeg", headers={"Cache-Control": "max-age=604800"})
    src = find_media_by_sha(sha)
    if not src:
        raise HTTPException(status_code=404, detail="找不到素材文件")
    return _serve_thumb_for_path(src, sha)


@app.get("/api/media/{sha}/file")
def media_file(sha: str):
    src = find_media_by_sha(sha)
    if not src:
        raise HTTPException(status_code=404, detail="找不到素材文件")
    mime, _ = mimetypes.guess_type(str(src))
    return FileResponse(src, media_type=mime or "application/octet-stream")


@app.get("/api/posts/{post_id}/thumb")
def post_media_thumb(post_id: int):
    src, cache_key = _resolve_post_media(post_id)
    return _serve_thumb_for_path(src, cache_key)


@app.get("/api/posts/{post_id}/file")
def post_media_file(post_id: int):
    src, _ = _resolve_post_media(post_id)
    mime, _ = mimetypes.guess_type(str(src))
    return FileResponse(src, media_type=mime or "application/octet-stream")


@app.post("/api/analytics/sync/{account}")
async def sync_analytics_route(account: str):
    return await sync_account_analytics(account)


@app.get("/api/queue-groups")
def list_queue_groups():
    with get_db() as conn:
        groups = [r["name"] for r in conn.execute("SELECT name FROM queue_groups ORDER BY created_at ASC").fetchall()]
        counts = {
            r["queue_group"]: r["c"]
            for r in conn.execute("SELECT queue_group, COUNT(*) as c FROM posts GROUP BY queue_group").fetchall()
        }
        for g in counts.keys():
            if g not in groups:
                groups.append(g)
    return [{"name": g, "count": counts.get(g, 0)} for g in groups]


@app.get("/api/weekly-slots")
def list_weekly_slots(account: str):
    with get_db() as conn:
        return [dict(row) for row in conn.execute(
            """SELECT s.id, s.weekday, s.posting_time, s.queue_group,
                      (SELECT COUNT(*) FROM posts p WHERE p.account = s.account
                       AND p.queue_group = s.queue_group AND p.status = 'weekly') AS waiting
               FROM weekly_slots s WHERE s.account = ? ORDER BY s.weekday, s.posting_time""",
            (account,),
        )]


@app.post("/api/weekly-slots")
def save_weekly_slot(
    account: str = Form(...),
    weekday: int = Form(..., ge=0, le=6),
    posting_time: str = Form(...),
    queue_group: str = Form(...),
    slot_id: Optional[int] = Form(None),
):
    if account != safe_account_name(account) or account not in (set(known_account_names()) | set(get_bsky_accounts())):
        raise HTTPException(status_code=400, detail="请选择已添加的账号")
    if not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", posting_time):
        raise HTTPException(status_code=400, detail="请输入有效的时分")
    try:
        with get_db() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not conn.execute(
                "SELECT 1 FROM queue_groups WHERE name = ? UNION SELECT 1 FROM posts WHERE queue_group = ?",
                (queue_group, queue_group),
            ).fetchone():
                raise HTTPException(status_code=400, detail="队列分组不存在")
            if slot_id is None:
                conn.execute(
                    "INSERT INTO weekly_slots (account, weekday, posting_time, queue_group) VALUES (?, ?, ?, ?)",
                    (account, weekday, posting_time, queue_group),
                )
            else:
                result = conn.execute(
                    "UPDATE weekly_slots SET weekday = ?, posting_time = ?, queue_group = ? WHERE id = ? AND account = ?",
                    (weekday, posting_time, queue_group, slot_id, account),
                )
                if not result.rowcount:
                    raise HTTPException(status_code=404, detail="周排期不存在")
    except sqlite3.IntegrityError as exc:
        raise HTTPException(status_code=409, detail="该账号在这个时间已有排期") from exc
    return {"status": "ok"}


@app.delete("/api/weekly-slots/{slot_id}")
def delete_weekly_slot(slot_id: int):
    with get_db() as conn:
        if not conn.execute("DELETE FROM weekly_slots WHERE id = ?", (slot_id,)).rowcount:
            raise HTTPException(status_code=404, detail="周排期不存在")
    return {"status": "deleted"}


@app.post("/api/queue-groups")
def create_queue_group(payload: dict = Body(...)):
    name = (payload.get("name") or "").strip()[:30]
    if not name:
        raise HTTPException(status_code=400, detail="分组名称不能为空")
    with get_db() as conn:
        conn.execute("INSERT OR IGNORE INTO queue_groups (name, created_at) VALUES (?, ?)", (name, datetime.now(TZ).isoformat(timespec="seconds")))
    return {"status": "ok", "name": name}


@app.put("/api/queue-groups/rename")
def rename_queue_group(payload: dict = Body(...)):
    old_name = payload.get("old_name")
    name = payload.get("name")
    if not isinstance(old_name, str) or not old_name or old_name == "默认队列":
        raise HTTPException(status_code=400, detail="请选择可重命名的队列分组")
    if not isinstance(name, str) or not 1 <= len(name.strip()) <= 30:
        raise HTTPException(status_code=400, detail="分组名称须为 1–30 个字符")
    name = name.strip()
    if old_name == name:
        return {"name": name}
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        groups = "SELECT name FROM queue_groups UNION SELECT queue_group FROM posts"
        if not conn.execute(f"SELECT 1 FROM ({groups}) WHERE name = ?", (old_name,)).fetchone():
            raise HTTPException(status_code=404, detail="原队列分组不存在")
        if conn.execute(f"SELECT 1 FROM ({groups}) WHERE name = ?", (name,)).fetchone():
            raise HTTPException(status_code=409, detail="已有同名队列分组")
        moved = conn.execute("UPDATE queue_groups SET name = ? WHERE name = ?", (name, old_name))
        if not moved.rowcount:
            conn.execute("INSERT INTO queue_groups (name, created_at) VALUES (?, ?)",
                         (name, datetime.now(TZ).isoformat(timespec="seconds")))
        conn.execute("UPDATE posts SET queue_group = ? WHERE queue_group = ?", (name, old_name))
        conn.execute("UPDATE weekly_slots SET queue_group = ? WHERE queue_group = ?", (name, old_name))
        conn.execute("UPDATE watch_rules SET queue_group = ? WHERE queue_group = ?", (name, old_name))
    return {"name": name}


@app.delete("/api/queue-groups/{name}")
def delete_queue_group(name: str):
    if name in ("默认队列",):
        raise HTTPException(status_code=400, detail="默认队列不能删除")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute("SELECT 1 FROM weekly_slots WHERE queue_group = ?", (name,)).fetchone():
            raise HTTPException(status_code=409, detail="请先修改或删除使用此队列分组的周排期")
        conn.execute("UPDATE watch_rules SET queue_group = '默认队列' WHERE queue_group = ?", (name,))
        conn.execute("UPDATE posts SET queue_group = '默认队列' WHERE queue_group = ?", (name,))
        conn.execute("DELETE FROM queue_groups WHERE name = ?", (name,))
    return {"status": "deleted"}


@app.post("/api/analytics/{ana_id}/repost")
def repost_from_analytics(
    ana_id: int,
    account: str = Form(...),
    queue_group: str = Form("爆款重发"),
    content: str = Form(""),
    scheduled_at: str = Form(...),
    jitter_minutes: float = Form(3),
    delete_after_hours: float = Form(0),
    del_jitter_minutes: float = Form(30),
):
    acc = safe_account_name(account)
    grp = queue_group.strip() or "爆款重发"
    platform = publishing_platform(acc)
    with get_db() as conn:
        ana = conn.execute("SELECT * FROM tweet_analytics WHERE id = ?", (ana_id,)).fetchone()
        if not ana:
            raise HTTPException(status_code=404, detail="未找到该分析记录")
        post_row = conn.execute("SELECT image_path FROM posts WHERE id = ?", (ana["post_id"],)).fetchone() if ana["post_id"] else None
        img_path = post_row["image_path"] if post_row and post_row["image_path"] and Path(post_row["image_path"]).exists() else None
        if not img_path and ana["sha256"]:
            fp_row = conn.execute("SELECT rel_path FROM used_fingerprints WHERE sha256 = ? LIMIT 1", (ana["sha256"],)).fetchone()
            if fp_row and fp_row["rel_path"]:
                cand = (NAS_ROOT.resolve() / fp_row["rel_path"].lstrip("/")).resolve()
                if cand.is_file():
                    img_path = str(cand)

        try:
            dt = datetime.fromisoformat(scheduled_at)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
        except ValueError:
            raise HTTPException(status_code=400, detail="排期时间格式无效")

        if jitter_minutes > 0:
            dt = dt + timedelta(seconds=random.randint(0, int(jitter_minutes * 60)))
        del_at = calc_delete_at(dt, delete_after_hours, del_jitter_minutes)

        text = content.replace("\r\n", "\n").strip()
        media_error = buffer_media_error(platform, Path(img_path).suffix.lower() if img_path else "")
        if media_error:
            raise HTTPException(status_code=400, detail=media_error)
        if not text and not img_path:
            raise HTTPException(status_code=400, detail="原媒体文件已不在本地/NAS，且文案为空，无法重发")

        conn.execute("INSERT OR IGNORE INTO queue_groups (name, created_at) VALUES (?, ?)", (grp, datetime.now(TZ).isoformat(timespec="seconds")))
        cur = conn.execute(
            "INSERT INTO posts (account, queue_group, content, image_path, sha256, file_name, scheduled_at, delete_at, status, created_at, platform) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (acc, grp, text, img_path, ana["sha256"], ana["file_name"], dt.isoformat(timespec="seconds"), del_at, datetime.now(TZ).isoformat(timespec="seconds"), platform),
        )
    return {"status": "ok", "id": cur.lastrowid, "queue_group": grp}


@app.get("/api/history")
def get_history(account: str = "", include_failed: bool = False):
    statuses = "('sent', 'deleted_on_x', 'failed')" if include_failed else "('sent', 'deleted_on_x')"
    with get_db() as conn:
        sql = f"""
            SELECT p.id, p.account, p.queue_group, p.content, p.image_path, p.sha256, p.file_name,
                   p.scheduled_at, p.sent_at, p.status, p.platform, p.connector, p.remote_post_id,
                   p.buffer_post_id, p.tweet_url, p.error_msg,
                   COALESCE(ta.likes, 0) AS likes,
                   COALESCE(ta.reposts, 0) AS reposts,
                   COALESCE(ta.replies, 0) AS replies,
                   COALESCE(ta.views, 0) AS views
            FROM posts p
            LEFT JOIN tweet_analytics ta ON ta.post_id = p.id
            WHERE p.status IN {statuses}
        """
        params = []
        if account:
            sql += " AND p.account = ?"
            params.append(safe_account_name(account))
        sql += " ORDER BY COALESCE(p.sent_at, p.scheduled_at) DESC, p.id DESC LIMIT 300"
        rows = conn.execute(sql, params).fetchall()
    return [dict(r) for r in rows]


@app.get("/api/posts")
def list_posts(queue_group: str = ""):
    with get_db() as conn:
        if queue_group:
            rows = conn.execute("SELECT * FROM posts WHERE queue_group = ? ORDER BY scheduled_at DESC, id DESC", (queue_group,)).fetchall()
        else:
            rows = conn.execute("SELECT * FROM posts ORDER BY scheduled_at DESC, id DESC").fetchall()
    return [dict(r) for r in rows]


@app.post("/api/posts")
async def create_post(
    account: str = Form("default"),
    content: str = Form(""),
    scheduled_at: str = Form(""),
    jitter_minutes: float = Form(0),
    nas_path: Optional[str] = Form(None),
    image: Optional[UploadFile] = File(None),
    delete_after_hours: float = Form(0),
    del_jitter_minutes: float = Form(30),
    queue_group: str = Form("默认队列"),
    use_weekly_calendar: bool = Form(False),
):
    acc = safe_account_name(account)
    text = content.replace("\r\n", "\n").strip()

    try:
        dt = datetime.now(TZ) if use_weekly_calendar else datetime.fromisoformat(scheduled_at)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=TZ)
    except ValueError:
        raise HTTPException(status_code=400, detail="时间格式无效")

    if not use_weekly_calendar and jitter_minutes > 0:
        dt = dt + timedelta(seconds=random.randint(0, int(jitter_minutes * 60)))

    media_name = (nas_path or "").strip() or (image.filename if image else None)
    platform = publishing_platform(acc)
    media_error = buffer_media_error(platform, Path(media_name).suffix.lower() if media_name else "")
    if media_error:
        raise HTTPException(status_code=400, detail=media_error)

    saved_image = None
    if nas_path and nas_path.strip():
        root_res = NAS_ROOT.resolve()
        candidate = (root_res / nas_path.strip().lstrip("/")).resolve()
        if not candidate.is_relative_to(root_res) or not candidate.is_file() or candidate.suffix.lower() not in MEDIA_EXTS:
            raise HTTPException(status_code=400, detail="所选 NAS 文件不存在")
        saved_image = str(candidate)
    elif image and image.filename:
        ext = Path(image.filename).suffix.lower()
        if ext not in MEDIA_EXTS:
            raise HTTPException(status_code=400, detail="不支持的媒体文件格式")
        fname = f"{uuid.uuid4().hex}{ext}"
        fpath = UPLOAD_DIR / fname
        fpath.write_bytes(await image.read())
        saved_image = str(fpath)

    if not text and not saved_image:
        raise HTTPException(status_code=400, detail="推文文字和媒体不能同时为空")

    del_at = calc_delete_at(dt, delete_after_hours, del_jitter_minutes)

    post_sha = None
    post_fname = None
    if saved_image:
        p_obj = Path(saved_image)
        post_fname = p_obj.name
        post_sha = await asyncio.to_thread(compute_file_sha256_simple, p_obj)

    with get_db() as conn:
        cur = conn.execute(
            "INSERT INTO posts (account, queue_group, content, image_path, sha256, file_name, scheduled_at, delete_at, status, created_at, platform) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (acc, (queue_group.strip() or "默认队列"), text, saved_image, post_sha, post_fname, dt.isoformat(timespec="seconds"), del_at, "weekly" if use_weekly_calendar else "pending", datetime.now(TZ).isoformat(timespec="seconds"), platform),
        )
    return {"status": "ok", "id": cur.lastrowid, "account": acc, "scheduled_at": dt.isoformat(timespec="seconds")}


@app.post("/api/posts/{post_id}/repost")
def repost_from_post(
    post_id: int,
    account: str = Form(...),
    queue_group: str = Form("爆款重发"),
    content: str = Form(""),
    scheduled_at: str = Form(...),
    jitter_minutes: float = Form(3),
    delete_after_hours: float = Form(0),
    del_jitter_minutes: float = Form(30),
):
    acc = safe_account_name(account)
    grp = queue_group.strip() or "爆款重发"
    platform = publishing_platform(acc)
    with get_db() as conn:
        orig = conn.execute("SELECT * FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not orig:
            raise HTTPException(status_code=404, detail="未找到原推文记录")
        img_path = orig["image_path"] if orig["image_path"] and Path(orig["image_path"]).exists() else None
        if not img_path and orig["sha256"]:
            fp_row = conn.execute("SELECT rel_path FROM used_fingerprints WHERE sha256 = ? LIMIT 1", (orig["sha256"],)).fetchone()
            if fp_row and fp_row["rel_path"]:
                cand = (NAS_ROOT.resolve() / fp_row["rel_path"].lstrip("/")).resolve()
                if cand.is_file():
                    img_path = str(cand)

        try:
            dt = datetime.fromisoformat(scheduled_at)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=TZ)
        except ValueError:
            raise HTTPException(status_code=400, detail="排期时间格式无效")

        if jitter_minutes > 0:
            dt = dt + timedelta(seconds=random.randint(0, int(jitter_minutes * 60)))
        del_at = calc_delete_at(dt, delete_after_hours, del_jitter_minutes)

        text = content.replace("\r\n", "\n").strip()
        media_error = buffer_media_error(platform, Path(img_path).suffix.lower() if img_path else "")
        if media_error:
            raise HTTPException(status_code=400, detail=media_error)
        if not text and not img_path:
            raise HTTPException(status_code=400, detail="原媒体文件已不在本地/NAS，且文案为空，无法重发")

        conn.execute("INSERT OR IGNORE INTO queue_groups (name, created_at) VALUES (?, ?)", (grp, datetime.now(TZ).isoformat(timespec="seconds")))
        cur = conn.execute(
            "INSERT INTO posts (account, queue_group, content, image_path, sha256, file_name, scheduled_at, delete_at, status, created_at, platform) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)",
            (acc, grp, text, img_path, orig["sha256"], orig["file_name"], dt.isoformat(timespec="seconds"), del_at, datetime.now(TZ).isoformat(timespec="seconds"), platform),
        )
    return {"status": "ok", "id": cur.lastrowid, "queue_group": grp}


@app.post("/api/posts/{post_id}/send-now")
async def send_now(post_id: int, background_tasks: BackgroundTasks):
    with get_db() as conn:
        row = conn.execute("SELECT status FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到该推文")
        if row["status"] == "weekly":
            raise HTTPException(status_code=409, detail="该推文正在等待周排期")
        if row["status"] == "sent":
            raise HTTPException(status_code=400, detail="该推文已发送")
        if row["status"] == "failed":
            conn.execute("UPDATE posts SET status = 'pending' WHERE id = ?", (post_id,))
    background_tasks.add_task(publish_post_by_id, post_id)
    return {"status": "queued"}


EDITABLE_STATUSES = ("pending", "failed")


def paused_accounts() -> set:
    """Accounts whose automatic queue sending is paused (stored in settings as a JSON list)."""
    try:
        return {str(x).strip().lower() for x in json.loads(get_setting("queue_paused_accounts", "[]") or "[]")}
    except (ValueError, TypeError):
        return set()


@app.get("/api/queue-pause")
def get_queue_pause():
    try:
        names = json.loads(get_setting("queue_paused_accounts", "[]") or "[]")
    except (ValueError, TypeError):
        names = []
    return {"accounts": sorted(str(x) for x in names if str(x).strip())}


@app.put("/api/queue-pause")
def put_queue_pause(payload: dict = Body(...)):
    accounts = sorted({str(a).strip() for a in (payload.get("accounts") or []) if str(a).strip()})
    with get_db() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES ('queue_paused_accounts', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (json.dumps(accounts, ensure_ascii=False),),
        )
    return {"accounts": accounts}


@app.patch("/api/posts/{post_id}")
def edit_post(post_id: int, payload: dict = Body(...)):
    with get_db() as conn:
        row = conn.execute("SELECT status FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到该推文")
        if row["status"] not in EDITABLE_STATUSES:
            raise HTTPException(status_code=409, detail="只能修改待发或失败的推文")
        sets, vals = [], []
        if "scheduled_at" in payload:
            t = parse_iso(payload.get("scheduled_at"))
            if not t:
                raise HTTPException(status_code=400, detail="发送时间无效")
            sets.append("scheduled_at = ?")
            vals.append(t.isoformat(timespec="seconds"))
        if "content" in payload:
            sets.append("content = ?")
            vals.append(_clean_text(str(payload.get("content") or "")))
        if not sets:
            raise HTTPException(status_code=400, detail="没有可修改的内容")
        conn.execute(f"UPDATE posts SET {', '.join(sets)} WHERE id = ?", (*vals, post_id))
    return {"status": "ok"}


@app.post("/api/posts/batch-reschedule")
def batch_reschedule(payload: dict = Body(...)):
    """Spread the given posts from `start`, `interval_minutes` apart, keeping their current order.
    Only pending or failed posts are moved; others are skipped."""
    try:
        ids = list(dict.fromkeys(int(x) for x in (payload.get("ids") or [])))
        step = int(payload.get("interval_minutes") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="参数无效")
    start = parse_iso(payload.get("start"))
    if not ids or not start or step < 0 or len(ids) > 1000:
        raise HTTPException(status_code=400, detail="参数无效（需要选择开始时间，间隔不能为负，最多 1000 条）")
    with get_db() as conn:
        rows = conn.execute(
            f"SELECT id, status, scheduled_at FROM posts WHERE id IN ({','.join('?' * len(ids))})", ids,
        ).fetchall()
        by_id = {r["id"]: r for r in rows}
        editable = [i for i in ids if i in by_id and by_id[i]["status"] in EDITABLE_STATUSES]
        editable.sort(key=lambda i: (parse_iso(by_id[i]["scheduled_at"]) or start, i))
        for n, pid in enumerate(editable):
            t = start + timedelta(minutes=step * n)
            conn.execute("UPDATE posts SET scheduled_at = ? WHERE id = ?", (t.isoformat(timespec="seconds"), pid))
    return {"updated": len(editable), "skipped": len(ids) - len(editable)}


@app.delete("/api/posts-sent")
def clear_sent_now():
    removed = cleanup_sent_posts(0)
    return {"status": "ok", "removed": removed}


@app.delete("/api/posts/{post_id}")
def delete_post(post_id: int):
    with get_db() as conn:
        row = conn.execute("SELECT image_path, screenshot_path FROM posts WHERE id = ?", (post_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="未找到该推文")
        conn.execute("DELETE FROM posts WHERE id = ?", (post_id,))
    if row["image_path"]:
        p = Path(row["image_path"]).resolve()
        if p.is_relative_to(UPLOAD_DIR.resolve()) and p.exists():
            p.unlink(missing_ok=True)
    if row["screenshot_path"]:
        (SCREENSHOT_DIR / os.path.basename(row["screenshot_path"])).unlink(missing_ok=True)
    return {"status": "deleted"}



@app.get("/screenshots/{filename}")
def get_screenshot(filename: str):
    fpath = SCREENSHOT_DIR / os.path.basename(filename)
    if not fpath.exists():
        raise HTTPException(status_code=404, detail="截图不存在")
    return FileResponse(fpath)


# ==== TG-BEGIN ====
# Telegram：从 NAS 选素材直接发到 Telegram（独立模块，不影响 X 的已用指纹）
import threading as _tg_threading
import time as _tg_time

TG_API = "https://api.telegram.org"
TG_FILE_LIMIT = 49 * 1024 * 1024
TG_REQ_LIMIT = 48 * 1024 * 1024
TG_PHOTO_LIMIT = 10 * 1024 * 1024
TG_TMP_DIR = DATA_DIR / "tg_tmp"
TG_JOBS: dict = {}
TG_PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp"}


def tg_init_db():
    try:
        with get_db() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS tg_sent (id INTEGER PRIMARY KEY AUTOINCREMENT, chat_id TEXT NOT NULL, "
                "chat_name TEXT, rel_path TEXT NOT NULL, size_mb REAL, sent_at TEXT NOT NULL, message_id TEXT, note TEXT)"
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_tg_sent_chat ON tg_sent(chat_id, rel_path)")
    except Exception as exc:
        print(f"[tg] init db failed: {exc}")


tg_init_db()


def _tg_set(key: str, value: str):
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, value))


def _tg_chats() -> list:
    try:
        v = json.loads(get_setting("tg_chats", "[]") or "[]")
        return [c for c in v if isinstance(c, dict) and c.get("chat_id")]
    except Exception:
        return []


def _tg_call(method: str, fields: Optional[dict] = None, files: Optional[dict] = None, timeout: int = 60, token: Optional[str] = None):
    token = token or get_setting("tg_bot_token", "")
    if not token:
        raise RuntimeError("还没有设置 Telegram Bot Token")
    url = f"{TG_API}/bot{token}/{method}"
    if files:
        boundary = "----xbot" + uuid.uuid4().hex
        parts = []
        for k, v in (fields or {}).items():
            if v is None:
                continue
            parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode("utf-8"))
        for k, (fname, data, mime) in files.items():
            safe = re.sub(r'["\r\n]', "_", fname)
            parts.append(
                f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"; filename="{safe}"\r\nContent-Type: {mime}\r\n\r\n'.encode("utf-8")
                + data + b"\r\n"
            )
        parts.append(f"--{boundary}--\r\n".encode())
        body = b"".join(parts)
        ctype = f"multipart/form-data; boundary={boundary}"
    else:
        body = json.dumps(fields or {}).encode("utf-8")
        ctype = "application/json"
    for attempt in range(4):
        req = Request(url, data=body, headers={"Content-Type": ctype}, method="POST")
        try:
            with urlopen(req, timeout=timeout) as r:
                d = json.loads(r.read().decode("utf-8"))
        except HTTPError as e:
            try:
                d = json.loads(e.read().decode("utf-8"))
            except Exception:
                raise RuntimeError(f"Telegram HTTP {e.code}")
        except URLError as e:
            raise RuntimeError(f"连不上 Telegram：{e.reason}")
        except TimeoutError:
            raise RuntimeError("连接 Telegram 超时")
        if d.get("ok"):
            return d.get("result")
        ra = (d.get("parameters") or {}).get("retry_after")
        if ra and attempt < 3:
            _tg_time.sleep(min(int(ra) + 1, 90))
            continue
        desc = d.get("description") or "Telegram 返回错误"
        if "chat not found" in desc:
            desc += "（机器人不在这个群/频道里，或 Chat ID 不对）"
        elif "not enough rights" in desc or "have no rights" in desc:
            desc += "（机器人在频道里需要管理员发帖权限）"
        raise RuntimeError(desc)
    raise RuntimeError("Telegram 限流，稍后再试")


def _tg_resolve(rel: str) -> Path:
    root = NAS_ROOT.resolve()
    p = (root / str(rel or "").strip().lstrip("/")).resolve()
    if p != root and not p.is_relative_to(root):
        raise HTTPException(status_code=400, detail="非法路径")
    return p


def _tg_skip_name(name: str) -> bool:
    return name.startswith((".", "@", "#")) or name == "lost+found"


def _tg_collect(files: list, folders: list, recursive: bool) -> list:
    root = NAS_ROOT.resolve()
    out, seen = [], set()

    def add(p: Path):
        rel = str(p.relative_to(root))
        if rel not in seen and p.suffix.lower() in MEDIA_EXTS and p.is_file():
            seen.add(rel)
            out.append(p)

    for rel in files or []:
        add(_tg_resolve(rel))
    for rel in folders or []:
        d = _tg_resolve(rel)
        if not d.is_dir() or d == root:
            continue
        if recursive:
            for dirpath, dirnames, filenames in os.walk(d):
                dirnames[:] = sorted(x for x in dirnames if not _tg_skip_name(x))
                for fn in sorted(filenames, key=str.lower):
                    if not _tg_skip_name(fn):
                        add(Path(dirpath) / fn)
        else:
            for p in sorted(d.iterdir(), key=lambda x: x.name.lower()):
                if not _tg_skip_name(p.name):
                    add(p)
    return out


def _tg_probe(p: Path) -> dict:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height:format=duration", "-of", "json", str(p)],
            capture_output=True, text=True, timeout=30,
        )
        d = json.loads(r.stdout or "{}")
        st = (d.get("streams") or [{}])[0]
        return {"width": int(st.get("width") or 0), "height": int(st.get("height") or 0), "duration": float((d.get("format") or {}).get("duration") or 0)}
    except Exception:
        return {"width": 0, "height": 0, "duration": 0.0}


def _tg_compress(src: Path, duration: float) -> Path:
    if duration <= 0:
        raise RuntimeError("无法读取视频时长，不能压缩")
    TG_TMP_DIR.mkdir(parents=True, exist_ok=True)
    out = TG_TMP_DIR / f"{uuid.uuid4().hex}.mp4"
    total_kbps = int(TG_FILE_LIMIT * 0.88 * 8 / 1000 / duration)
    for v_kbps in (total_kbps - 128, int((total_kbps - 128) * 0.8)):
        if v_kbps < 200:
            raise RuntimeError(f"视频太长（{int(duration)} 秒），压到 50MB 以内画质太差，已跳过")
        cmd = [
            "ffmpeg", "-y", "-v", "error", "-i", str(src),
            "-vf", "scale=w='if(gte(iw,ih),min(1280,iw),-2)':h='if(gte(iw,ih),-2,min(1280,ih))'",
            "-c:v", "libx264", "-preset", "veryfast", "-b:v", f"{v_kbps}k", "-maxrate", f"{int(v_kbps * 1.4)}k", "-bufsize", f"{v_kbps * 2}k",
            "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart", str(out),
        ]
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=int(duration * 4) + 300)
        if r.returncode == 0 and out.exists() and 0 < out.stat().st_size <= TG_FILE_LIMIT:
            return out
    out.unlink(missing_ok=True)
    raise RuntimeError("压缩失败或压缩后仍超过 50MB")


def _tg_prepare(p: Path, compress: bool) -> dict:
    ext = p.suffix.lower()
    size = p.stat().st_size
    item = {"path": p, "name": p.name, "send_path": p, "tmp": None, "meta": {}}
    if ext in VIDEO_EXTS:
        item["kind"] = "video"
        meta = _tg_probe(p)
        if size > TG_FILE_LIMIT:
            if not compress:
                raise RuntimeError(f"文件 {round(size / 1048576)}MB，超过 Telegram 机器人 50MB 上限（可勾选「自动压缩」）")
            item["tmp"] = item["send_path"] = _tg_compress(p, meta["duration"])
            item["name"] = p.stem + ".mp4"
            meta = _tg_probe(item["send_path"])
        item["meta"] = meta
    elif ext == ".gif":
        item["kind"] = "animation"
    elif ext in TG_PHOTO_EXTS and size <= TG_PHOTO_LIMIT:
        item["kind"] = "photo"
    else:
        item["kind"] = "document"
    if item["send_path"].stat().st_size > TG_FILE_LIMIT:
        raise RuntimeError("文件超过 Telegram 机器人 50MB 上限")
    item["size"] = item["send_path"].stat().st_size
    return item


def _tg_mime(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def _tg_send_single(chat_id: str, item: dict, caption: str) -> str:
    kind = item["kind"]
    method = {"photo": "sendPhoto", "video": "sendVideo", "animation": "sendAnimation", "document": "sendDocument"}[kind]
    fields = {"chat_id": chat_id, "caption": caption or None}
    if kind == "video":
        m = item["meta"]
        fields.update({"supports_streaming": "true", "width": m.get("width") or None, "height": m.get("height") or None,
                       "duration": int(m.get("duration") or 0) or None})
    data = item["send_path"].read_bytes()
    res = _tg_call(method, fields, {kind: (item["name"], data, _tg_mime(item["name"]))}, timeout=600)
    return str((res or {}).get("message_id", ""))


def _tg_send_album(chat_id: str, items: list, caption: str) -> str:
    media, files = [], {}
    for i, it in enumerate(items):
        key = f"f{i}"
        m = {"type": it["kind"], "media": f"attach://{key}"}
        if i == 0 and caption:
            m["caption"] = caption
        if it["kind"] == "video":
            meta = it["meta"]
            m["supports_streaming"] = True
            for k in ("width", "height"):
                if meta.get(k):
                    m[k] = meta[k]
            if meta.get("duration"):
                m["duration"] = int(meta["duration"])
        media.append(m)
        files[key] = (it["name"], it["send_path"].read_bytes(), _tg_mime(it["name"]))
    res = _tg_call("sendMediaGroup", {"chat_id": chat_id, "media": json.dumps(media, ensure_ascii=False)}, files, timeout=900)
    return ",".join(str(x.get("message_id", "")) for x in (res or []))


def _tg_record(chat_id: str, chat_name: str, items: list, message_id: str):
    root = NAS_ROOT.resolve()
    now = datetime.now(TZ).isoformat(timespec="seconds")
    with get_db() as conn:
        for it in items:
            note = "已压缩" if it.get("tmp") else ""
            conn.execute(
                "INSERT INTO tg_sent (chat_id, chat_name, rel_path, size_mb, sent_at, message_id, note) VALUES (?,?,?,?,?,?,?)",
                (chat_id, chat_name, str(it["path"].relative_to(root)), round(it["path"].stat().st_size / 1048576, 1), now, message_id, note),
            )


def _tg_run_job(job_id: str):
    job = TG_JOBS[job_id]
    chat_id, chat_name, caption = job["chat_id"], job["chat_name"], job["caption"]
    pending: list = []

    def log_err(name, exc):
        job["failed"] += 1
        job["errors"].append(f"{name}：{exc}")

    def cleanup(items):
        for it in items:
            if it.get("tmp"):
                Path(it["tmp"]).unlink(missing_ok=True)

    def flush():
        nonlocal pending
        batch, pending = pending, []
        if not batch:
            return
        try:
            if len(batch) == 1:
                mid = _tg_send_single(chat_id, batch[0], caption if job["caption_each"] or job["sent"] == 0 else "")
            else:
                mid = _tg_send_album(chat_id, batch, caption if job["caption_each"] or job["sent"] == 0 else "")
            _tg_record(chat_id, chat_name, batch, mid)
            job["sent"] += len(batch)
        except Exception as exc:
            if len(batch) > 1:
                # 相册失败时逐个重试，避免一个坏文件拖累整组
                for it in batch:
                    try:
                        mid = _tg_send_single(chat_id, it, caption if job["caption_each"] or job["sent"] == 0 else "")
                        _tg_record(chat_id, chat_name, [it], mid)
                        job["sent"] += 1
                    except Exception as exc2:
                        log_err(it["path"].name, exc2)
                    _tg_time.sleep(1.5)
            else:
                log_err(batch[0]["path"].name, exc)
        finally:
            cleanup(batch)
        _tg_time.sleep(1.5)

    try:
        for p in job["paths"]:
            if job["cancel"]:
                break
            job["current"] = p.name
            try:
                it = _tg_prepare(p, job["compress"])
            except Exception as exc:
                log_err(p.name, exc)
                continue
            if job["album"] and it["kind"] in ("photo", "video"):
                if len(pending) >= 10 or sum(x["size"] for x in pending) + it["size"] > TG_REQ_LIMIT:
                    flush()
                pending.append(it)
            else:
                flush()
                pending.append(it)
                flush()
        if not job["cancel"]:
            flush()
        else:
            cleanup(pending)
    except Exception as exc:
        job["errors"].append(f"任务中断：{exc}")
    job["current"] = ""
    job["status"] = "cancelled" if job["cancel"] else "done"
    job["finished_at"] = datetime.now(TZ).isoformat(timespec="seconds")


@app.get("/api/telegram/settings")
def tg_get_settings():
    token = get_setting("tg_bot_token", "")
    tags_map = get_account_tags()
    chats = []
    for c in _tg_chats():
        item = dict(c)
        item["tags"] = tags_map.get(f"tg:{item.get('chat_id', '')}", [])
        chats.append(item)
    return {
        "has_token": bool(token),
        "token_masked": (token[:6] + "…" + token[-4:]) if len(token) > 12 else "",
        "bot_username": get_setting("tg_bot_username", ""),
        "chats": chats,
    }


@app.post("/api/telegram/settings")
def tg_save_settings(payload: dict = Body(...)):
    token = str(payload.get("token") or "").strip()
    if token:
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token):
            raise HTTPException(status_code=400, detail="Token 格式不对，应类似 123456789:AA…")
        try:
            me = _tg_call("getMe", token=token, timeout=20)
        except RuntimeError as exc:
            raise HTTPException(status_code=400, detail=f"Token 验证失败：{exc}")
        _tg_set("tg_bot_token", token)
        _tg_set("tg_bot_username", (me or {}).get("username", ""))
    if "chats" in payload:
        chats = []
        for c in payload.get("chats") or []:
            cid = str((c or {}).get("chat_id") or "").strip()
            if not cid:
                continue
            if not re.fullmatch(r"-?\d+|@[A-Za-z0-9_]{4,}", cid):
                raise HTTPException(status_code=400, detail=f"Chat ID 格式不对：{cid}")
            chats.append({"name": str(c.get("name") or cid).strip()[:60], "chat_id": cid})
        _tg_set("tg_chats", json.dumps(chats, ensure_ascii=False))
    return tg_get_settings()


@app.get("/api/telegram/discover")
def tg_discover():
    try:
        ups = _tg_call("getUpdates", {"limit": 100}, timeout=30)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    found = {}
    for u in ups or []:
        for key in ("message", "channel_post", "my_chat_member", "edited_message"):
            chat = (u.get(key) or {}).get("chat")
            if chat:
                found[str(chat["id"])] = {
                    "chat_id": str(chat["id"]),
                    "title": chat.get("title") or " ".join(x for x in (chat.get("first_name"), chat.get("last_name")) if x) or chat.get("username") or str(chat["id"]),
                    "type": chat.get("type", ""),
                }
    return {"chats": list(found.values())}


@app.post("/api/telegram/test")
def tg_test(payload: dict = Body(...)):
    cid = str(payload.get("chat_id") or "").strip()
    try:
        _tg_call("sendMessage", {"chat_id": cid, "text": "✅ AutoSocial：Telegram 连接测试成功"}, timeout=20)
    except RuntimeError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"ok": True}


@app.get("/api/telegram/browse")
def tg_browse(subpath: str = "", chat_id: str = ""):
    data = list_nas_media(subpath)
    sent = {}
    if chat_id and data["files"]:
        with get_db() as conn:
            for r in conn.execute(
                "SELECT rel_path, MAX(sent_at) AS t FROM tg_sent WHERE chat_id = ? AND rel_path LIKE ? GROUP BY rel_path",
                (chat_id, (data["current"] + "/%") if data["current"] else "%"),
            ).fetchall():
                sent[r["rel_path"]] = r["t"]
    for f in data["files"]:
        f["sent_at"] = sent.get(f["rel_path"])
    return data


@app.get("/api/telegram/thumb")
def tg_thumb(rel: str):
    src = _tg_resolve(rel)
    if not src.is_file() or src.suffix.lower() not in MEDIA_EXTS:
        raise HTTPException(status_code=404, detail="找不到文件")
    key = hashlib.sha1(f"{rel}|{src.stat().st_mtime}".encode()).hexdigest()
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    thumb = THUMB_DIR / f"tg_{key}.jpg"
    if not thumb.exists():
        tmp = THUMB_DIR / f".tg_{key}.{uuid.uuid4().hex[:6]}.jpg"
        is_video = src.suffix.lower() in VIDEO_EXTS
        for seek in (["-ss", "1"] if is_video else []), []:
            try:
                subprocess.run(
                    ["ffmpeg", "-y", "-v", "error", *seek, "-i", str(src), "-frames:v", "1",
                     "-vf", "scale=240:240:force_original_aspect_ratio=increase,crop=240:240", "-q:v", "5", str(tmp)],
                    capture_output=True, timeout=25,
                )
            except Exception:
                pass
            if tmp.exists() and tmp.stat().st_size > 0:
                tmp.replace(thumb)
                break
        tmp.unlink(missing_ok=True)
        if not thumb.exists():
            raise HTTPException(status_code=404, detail="无法生成预览")
    return FileResponse(thumb, media_type="image/jpeg", headers={"Cache-Control": "max-age=604800"})


@app.post("/api/telegram/send")
def tg_send(payload: dict = Body(...)):
    if not get_setting("tg_bot_token", ""):
        raise HTTPException(status_code=400, detail="请先保存 Telegram Bot Token")
    cid = str(payload.get("chat_id") or "").strip()
    chat = next((c for c in _tg_chats() if c["chat_id"] == cid), None)
    if not chat:
        raise HTTPException(status_code=400, detail="请选择一个已添加的发送目标")
    if any(j["status"] == "running" and j["chat_id"] == cid for j in TG_JOBS.values()):
        raise HTTPException(status_code=409, detail="这个目标已有发送任务在进行中，请等它完成")
    paths = _tg_collect(payload.get("files") or [], payload.get("folders") or [], bool(payload.get("recursive")))
    skipped = 0
    if payload.get("skip_sent", True) and paths:
        root = NAS_ROOT.resolve()
        with get_db() as conn:
            done = {r["rel_path"] for r in conn.execute("SELECT DISTINCT rel_path FROM tg_sent WHERE chat_id = ?", (cid,)).fetchall()}
        before = len(paths)
        paths = [p for p in paths if str(p.relative_to(root)) not in done]
        skipped = before - len(paths)
    if not paths:
        raise HTTPException(status_code=400, detail=f"没有要发送的素材{f'（{skipped} 个之前已发过，已跳过）' if skipped else ''}")
    if len(paths) > 500:
        raise HTTPException(status_code=400, detail=f"一次最多发 500 个文件，现在选了 {len(paths)} 个")
    job_id = uuid.uuid4().hex[:10]
    TG_JOBS[job_id] = {
        "id": job_id, "chat_id": cid, "chat_name": chat["name"], "caption": str(payload.get("caption") or "").strip()[:1024],
        "caption_each": bool(payload.get("caption_each")), "album": bool(payload.get("album", True)), "compress": bool(payload.get("compress", True)),
        "paths": paths, "total": len(paths), "skipped": skipped, "sent": 0, "failed": 0, "errors": [], "current": "",
        "status": "running", "cancel": False, "started_at": datetime.now(TZ).isoformat(timespec="seconds"), "finished_at": None,
    }
    for k in [k for k, j in TG_JOBS.items() if j["status"] != "running"][:-20]:
        TG_JOBS.pop(k, None)
    _tg_threading.Thread(target=_tg_run_job, args=(job_id,), daemon=True).start()
    return tg_job(job_id)


@app.get("/api/telegram/jobs/{job_id}")
def tg_job(job_id: str):
    j = TG_JOBS.get(job_id)
    if not j:
        raise HTTPException(status_code=404, detail="任务不存在（后台可能已重启）")
    return {k: v for k, v in j.items() if k != "paths"}


@app.get("/api/telegram/jobs")
def tg_jobs():
    return [tg_job(k) for k, j in TG_JOBS.items() if j["status"] == "running"]


@app.post("/api/telegram/jobs/{job_id}/cancel")
def tg_cancel(job_id: str):
    j = TG_JOBS.get(job_id)
    if not j:
        raise HTTPException(status_code=404, detail="任务不存在")
    j["cancel"] = True
    return tg_job(job_id)


@app.get("/api/telegram/history")
def tg_history(limit: int = 50):
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM tg_sent ORDER BY id DESC LIMIT ?", (max(1, min(limit, 300)),)).fetchall()
    return [dict(r) for r in rows]


@app.delete("/api/telegram/history")
def tg_clear_history(chat_id: str = "", rel_path: str = ""):
    with get_db() as conn:
        if rel_path:
            conn.execute("DELETE FROM tg_sent WHERE chat_id = ? AND rel_path = ?", (chat_id, rel_path))
        elif chat_id:
            conn.execute("DELETE FROM tg_sent WHERE chat_id = ?", (chat_id,))
    return {"ok": True}
# ---------- Telegram 自动取料规则 ----------
def tg_init_rules():
    try:
        with get_db() as conn:
            conn.execute(
                "CREATE TABLE IF NOT EXISTS tg_rules (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT, chat_id TEXT NOT NULL, "
                "nas_folder TEXT NOT NULL, recursive INTEGER NOT NULL DEFAULT 1, pick_order TEXT NOT NULL DEFAULT 'random', "
                "per_run INTEGER NOT NULL DEFAULT 1, schedule_mode TEXT NOT NULL DEFAULT 'interval', interval_value REAL NOT NULL DEFAULT 60, "
                "interval_unit TEXT NOT NULL DEFAULT 'minutes', active_start TEXT DEFAULT '08:00', active_end TEXT DEFAULT '23:30', "
                "time_slots TEXT DEFAULT '', jitter_mins REAL NOT NULL DEFAULT 0, caption_pool TEXT DEFAULT '', album INTEGER NOT NULL DEFAULT 1, "
                "compress INTEGER NOT NULL DEFAULT 1, enabled INTEGER NOT NULL DEFAULT 1, next_run_at TEXT, last_run_at TEXT, last_status TEXT, "
                "created_at TEXT)"
            )
    except Exception as exc:
        print(f"[tg] init rules failed: {exc}")


tg_init_rules()


def _tg_rule_candidates(rule) -> list:
    folder = _tg_resolve(rule["nas_folder"])
    if not folder.is_dir():
        raise RuntimeError(f"文件夹不存在：/{rule['nas_folder']}")
    paths = _tg_collect([], [rule["nas_folder"]], bool(rule["recursive"]))
    root = NAS_ROOT.resolve()
    with get_db() as conn:
        done = {r["rel_path"] for r in conn.execute("SELECT DISTINCT rel_path FROM tg_sent WHERE chat_id = ?", (rule["chat_id"],)).fetchall()}
    return [p for p in paths if str(p.relative_to(root)) not in done]


def _tg_rule_stock(rule) -> dict:
    try:
        left = len(_tg_rule_candidates(rule))
    except Exception:
        return {"remaining": None, "days": None}
    per_day = None
    try:
        per_day = _per_day(rule) * max(1, int(rule["per_run"] or 1))
    except Exception:
        pass
    return {"remaining": left, "days": round(left / per_day, 1) if per_day else None}


def _tg_next_run(rule, now_dt: datetime) -> datetime:
    nxt = calc_next_watch_run(now_dt, rule)
    j = float(rule["jitter_mins"] or 0)
    if j > 0:
        nxt += timedelta(minutes=random.uniform(0, j))
    return nxt


def tg_run_rule(rule_id: int, manual: bool = False) -> str:
    with get_db() as conn:
        rule = conn.execute("SELECT * FROM tg_rules WHERE id = ?", (rule_id,)).fetchone()
    if not rule or (not manual and not rule["enabled"]):
        return ""
    now_dt = datetime.now(TZ)
    chat = next((c for c in _tg_chats() if c["chat_id"] == rule["chat_id"]), None)
    status = ""
    try:
        if not get_setting("tg_bot_token", ""):
            raise RuntimeError("还没有设置 Bot Token")
        if not chat:
            raise RuntimeError("发送目标已被删除")
        if any(j["status"] == "running" and j["chat_id"] == rule["chat_id"] for j in TG_JOBS.values()):
            raise RuntimeError("该目标正有其他发送任务，这次跳过")
        cands = _tg_rule_candidates(rule)
        if not cands:
            raise RuntimeError("素材已用完（文件夹里的文件都已发过）")
        order = rule["pick_order"] or "random"
        n = max(1, min(10, int(rule["per_run"] or 1)))
        if order == "name":
            picked = cands[:n]
        elif order == "newest":
            picked = sorted(cands, key=lambda p: p.stat().st_mtime, reverse=True)[:n]
        elif order == "oldest":
            picked = sorted(cands, key=lambda p: p.stat().st_mtime)[:n]
        else:
            picked = random.sample(cands, min(n, len(cands)))
        pool = [x.strip() for x in re.split(r"\n\s*---\s*\n", rule["caption_pool"] or "") if x.strip()]
        caption = random.choice(pool).replace("{name}", picked[0].stem)[:1024] if pool else ""
        job_id = "r" + uuid.uuid4().hex[:9]
        TG_JOBS[job_id] = {
            "id": job_id, "chat_id": rule["chat_id"], "chat_name": chat["name"], "caption": caption, "caption_each": False,
            "album": bool(rule["album"]), "compress": bool(rule["compress"]), "paths": picked, "total": len(picked), "skipped": 0,
            "sent": 0, "failed": 0, "errors": [], "current": "", "status": "running", "cancel": False, "rule_id": rule_id,
            "started_at": now_dt.isoformat(timespec="seconds"), "finished_at": None,
        }
        _tg_run_job(job_id)
        j = TG_JOBS[job_id]
        status = f"发出 {j['sent']} 个" + (f"，失败 {j['failed']} 个：{'；'.join(j['errors'])[:300]}" if j["failed"] else "")
        status = ("✓ " if j["sent"] and not j["failed"] else "⚠ ") + status
    except Exception as exc:
        status = f"⚠ {exc}"
    with get_db() as conn:
        cur = conn.execute("SELECT * FROM tg_rules WHERE id = ?", (rule_id,)).fetchone()
        nxt = cur["next_run_at"] if cur else None
        if cur and not manual:
            nxt = _tg_next_run(cur, datetime.now(TZ)).isoformat(timespec="seconds")
        conn.execute("UPDATE tg_rules SET last_run_at = ?, last_status = ?, next_run_at = ? WHERE id = ?",
                     (now_dt.isoformat(timespec="seconds"), status[:500], nxt, rule_id))
    return status


TG_ALERT_CONFIG_KEY = "tg_alert_config"
TG_ALERT_STATE_KEY = "tg_alert_state"
LOW_STOCK_DAYS = 3


def _tg_alert_config() -> dict:
    try:
        cfg = json.loads(get_setting(TG_ALERT_CONFIG_KEY, "{}") or "{}")
    except (ValueError, TypeError):
        cfg = {}
    return {"enabled": bool(cfg.get("enabled", True)), "chat_id": str(cfg.get("chat_id") or "")}


def _tg_alert_state() -> dict:
    try:
        return json.loads(get_setting(TG_ALERT_STATE_KEY, "{}") or "{}")
    except (ValueError, TypeError):
        return {}


def _save_json_setting(key: str, value) -> None:
    with get_db() as conn:
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, json.dumps(value, ensure_ascii=False)),
        )


def _tg_alert_target() -> Optional[str]:
    cfg = _tg_alert_config()
    if not cfg["enabled"] or not get_setting("tg_bot_token", ""):
        return None
    if cfg["chat_id"]:
        return cfg["chat_id"]
    chats = _tg_chats()
    return str(chats[0]["chat_id"]) if chats else None


def tg_alert_check() -> dict:
    """Send Telegram alerts for: a post that failed for good, a Buffer channel that got disconnected,
    and a watch rule whose material is about to run out. Each alert is sent once; the state is kept in settings."""
    target = _tg_alert_target()
    if target is None:
        return {"sent": 0, "reason": "未开启或没有可用的 Telegram 聊天"}
    state = _tg_alert_state()
    sent = []
    failed_items = []
    # 1) final failures (status failed). The first run only sets the starting point, so old failures are not re-announced.
    with get_db() as conn:
        if "last_failed_id" not in state:
            top = conn.execute("SELECT COALESCE(MAX(id), 0) m FROM posts WHERE status = 'failed'").fetchone()["m"]
            state["last_failed_id"] = int(top or 0)
        new_failed = conn.execute(
            "SELECT id, account, file_name, error_msg FROM posts WHERE status = 'failed' AND id > ? ORDER BY id",
            (int(state["last_failed_id"]),),
        ).fetchall()
    for r in new_failed:
        failed_items.append((r["id"], f"❌ 推文发送失败（#{r['id']}，{r['account']}）：{(r['file_name'] or '纯文字')}\n{(r['error_msg'] or '')[:300]}"))
    # 2) Buffer channel disconnected (one alert per account until it reconnects)
    try:
        bcfg = get_buffer_settings()
        channels, _errors = fetch_channels_live(force=False)
        for acc, cid in (bcfg.get("channel_map") or {}).items():
            ch = channels.get(cid) or {}
            key = f"disc:{acc}"
            if ch.get("isDisconnected") and not state.get(key):
                sent.append((key, f"⚠️ 账号 {acc} 的 Buffer 频道已断开连接，自动发送会失败，请在 Buffer 里重新连接。"))
            elif not ch.get("isDisconnected") and state.get(key):
                state.pop(key, None)
    except Exception as exc:
        print(f"[tg alert] channel check failed: {exc}")
    # 3) watch rules running low on material (one alert until it recovers)
    with get_db() as conn:
        rules = conn.execute("SELECT * FROM watch_rules WHERE enabled = 1").fetchall()
    for rule in rules:
        try:
            days = (rule_stock(rule) or {}).get("days_left")
        except Exception:
            continue
        key = f"low:{rule['id']}"
        if days is not None and days < LOW_STOCK_DAYS and not state.get(key):
            sent.append((key, f"📉 素材快用完了：{rule['account']}（{(rule['nas_folder'] or '').split('/')[-1]}），约还剩 {days} 天，请补充新素材。"))
        elif days is not None and days >= LOW_STOCK_DAYS and state.get(key):
            state.pop(key, None)
    # send; the failure watermark only moves past alerts that were actually delivered
    delivered = []
    for key, text in sent:
        try:
            _tg_call("sendMessage", {"chat_id": target, "text": text}, timeout=20)
            state[key] = 1
            delivered.append(key)
        except Exception as exc:
            print(f"[tg alert] send failed: {exc}")
            break
    for fid, text in failed_items:
        try:
            _tg_call("sendMessage", {"chat_id": target, "text": text}, timeout=20)
            state["last_failed_id"] = fid
            delivered.append(f"failed:{fid}")
        except Exception as exc:
            print(f"[tg alert] send failed: {exc}")
            break
    _save_json_setting(TG_ALERT_STATE_KEY, state)
    return {"sent": len(delivered), "pending": max(0, len(sent) + len(failed_items) - len(delivered))}


async def tg_alert_job():
    await asyncio.to_thread(tg_alert_check)


@app.get("/api/tg-alerts")
def get_tg_alerts():
    cfg = _tg_alert_config()
    return {**cfg, "target": _tg_alert_target(), "chats": [{"chat_id": c["chat_id"], "name": c.get("name", "")} for c in _tg_chats()]}


@app.put("/api/tg-alerts")
def put_tg_alerts(payload: dict = Body(...)):
    cfg = {"enabled": bool(payload.get("enabled", True)), "chat_id": str(payload.get("chat_id") or "")}
    _save_json_setting(TG_ALERT_CONFIG_KEY, cfg)
    return get_tg_alerts()


@app.post("/api/tg-alerts/test")
def test_tg_alerts():
    target = _tg_alert_target()
    if target is None:
        raise HTTPException(status_code=400, detail="没有可用的 Telegram 聊天，或提醒已关闭")
    try:
        _tg_call("sendMessage", {"chat_id": target, "text": "✅ AutoSocial 提醒测试：发送失败、频道断开、素材不足时会在这里通知。"}, timeout=20)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"发送失败：{exc}")
    return {"status": "ok"}


def tg_check_rules():
    now_s = datetime.now(TZ).isoformat(timespec="seconds")
    with get_db() as conn:
        due = [r["id"] for r in conn.execute(
            "SELECT id FROM tg_rules WHERE enabled = 1 AND next_run_at IS NOT NULL AND next_run_at <= ? ORDER BY next_run_at", (now_s,)).fetchall()]
    for rid in due:
        try:
            tg_run_rule(rid)
        except Exception as exc:
            print(f"[tg] rule {rid} failed: {exc}")


try:
    scheduler.add_job(tg_check_rules, "interval", seconds=30, id="tg_rules", replace_existing=True, max_instances=1, coalesce=True)
    scheduler.add_job(tg_alert_job, "interval", minutes=5, id="tg_alerts", replace_existing=True, max_instances=1, coalesce=True)
except Exception as exc:
    print(f"[tg] schedule failed: {exc}")


TG_RULE_FIELDS = ("name", "chat_id", "nas_folder", "recursive", "pick_order", "per_run", "schedule_mode", "interval_value", "interval_unit",
                  "active_start", "active_end", "time_slots", "jitter_mins", "caption_pool", "album", "compress", "enabled", "next_run_at")


def _tg_rule_payload(p: dict) -> dict:
    d = {}
    cid = str(p.get("chat_id") or "").strip()
    if not any(c["chat_id"] == cid for c in _tg_chats()):
        raise HTTPException(status_code=400, detail="请选择一个已添加的发送目标")
    folder = str(p.get("nas_folder") or "").strip().strip("/")
    f = _tg_resolve(folder)
    if not folder or not f.is_dir():
        raise HTTPException(status_code=400, detail="请选择一个存在的 NAS 文件夹")
    mode = p.get("schedule_mode") if p.get("schedule_mode") in ("interval", "slots") else "interval"
    unit = p.get("interval_unit") if p.get("interval_unit") in ("minutes", "hours", "days", "weeks", "months") else "minutes"
    try:
        val = float(p.get("interval_value") or 60)
        per_run = int(p.get("per_run") or 1)
        jitter = float(p.get("jitter_mins") or 0)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="间隔、每次数量和延迟须为数字")
    if val <= 0 or (unit == "minutes" and val < 5):
        raise HTTPException(status_code=400, detail="间隔至少 5 分钟")
    if not 1 <= per_run <= 10:
        raise HTTPException(status_code=400, detail="每次发送数量须在 1–10 之间")
    if mode == "slots" and not re.search(r"\d{1,2}:\d{2}", str(p.get("time_slots") or "")):
        raise HTTPException(status_code=400, detail="请填写每日时间点，如 09:00, 20:30")
    nxt = parse_iso(p.get("next_run_at")) if p.get("next_run_at") else None
    if nxt and nxt.tzinfo is None:
        nxt = nxt.replace(tzinfo=TZ)
    d.update({
        "name": str(p.get("name") or "").strip()[:60], "chat_id": cid, "nas_folder": folder,
        "recursive": 1 if p.get("recursive", True) else 0,
        "pick_order": p.get("pick_order") if p.get("pick_order") in ("random", "name", "newest", "oldest") else "random",
        "per_run": per_run, "schedule_mode": mode, "interval_value": val, "interval_unit": unit,
        "active_start": account_window("tg:" + str(cid))[0], "active_end": account_window("tg:" + str(cid))[1],
        "time_slots": str(p.get("time_slots") or "")[:300], "jitter_mins": max(0.0, min(jitter, 600.0)),
        "caption_pool": str(p.get("caption_pool") or "")[:8000], "album": 1 if p.get("album", True) else 0,
        "compress": 1 if p.get("compress", True) else 0, "enabled": 1 if p.get("enabled", True) else 0,
    })
    if not nxt:
        nxt = _tg_next_run(d, datetime.now(TZ)) if mode == "slots" else datetime.now(TZ) + timedelta(minutes=1)
    d["next_run_at"] = nxt.isoformat(timespec="seconds")
    return d


@app.get("/api/telegram/rules")
def tg_list_rules():
    with get_db() as conn:
        rows = conn.execute("SELECT * FROM tg_rules ORDER BY id DESC").fetchall()
    names = {c["chat_id"]: c["name"] for c in _tg_chats()}
    out = []
    for r in rows:
        d = dict(r)
        d["chat_name"] = names.get(d["chat_id"], d["chat_id"] + "（已删除）")
        d["stock"] = _tg_rule_stock(r)
        out.append(d)
    return out


@app.post("/api/telegram/rules")
def tg_create_rule(payload: dict = Body(...)):
    d = _tg_rule_payload(payload)
    d["created_at"] = datetime.now(TZ).isoformat(timespec="seconds")
    with get_db() as conn:
        cur = conn.execute(f"INSERT INTO tg_rules ({','.join(d)}) VALUES ({','.join('?' * len(d))})", tuple(d.values()))
    return {"id": cur.lastrowid}


@app.put("/api/telegram/rules/{rule_id}")
def tg_update_rule(rule_id: int, payload: dict = Body(...)):
    d = _tg_rule_payload(payload)
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM tg_rules WHERE id = ?", (rule_id,)).fetchone():
            raise HTTPException(status_code=404, detail="规则不存在")
        conn.execute(f"UPDATE tg_rules SET {','.join(k + ' = ?' for k in d)} WHERE id = ?", (*d.values(), rule_id))
    return {"ok": True}


@app.post("/api/telegram/rules/{rule_id}/toggle")
def tg_toggle_rule(rule_id: int):
    with get_db() as conn:
        r = conn.execute("SELECT * FROM tg_rules WHERE id = ?", (rule_id,)).fetchone()
        if not r:
            raise HTTPException(status_code=404, detail="规则不存在")
        en = 0 if r["enabled"] else 1
        nxt = r["next_run_at"]
        if en and (not nxt or (parse_iso(nxt) and parse_iso(nxt) < datetime.now(TZ))):
            nxt = _tg_next_run(r, datetime.now(TZ)).isoformat(timespec="seconds")
        conn.execute("UPDATE tg_rules SET enabled = ?, next_run_at = ? WHERE id = ?", (en, nxt, rule_id))
    return {"enabled": bool(en)}


@app.post("/api/telegram/rules/{rule_id}/run-now")
def tg_run_rule_now(rule_id: int):
    with get_db() as conn:
        if not conn.execute("SELECT 1 FROM tg_rules WHERE id = ?", (rule_id,)).fetchone():
            raise HTTPException(status_code=404, detail="规则不存在")
        conn.execute("UPDATE tg_rules SET last_status = ? WHERE id = ?", ("… 正在发送", rule_id))
    _tg_threading.Thread(target=tg_run_rule, args=(rule_id, True), daemon=True).start()
    return {"ok": True}


@app.delete("/api/telegram/rules/{rule_id}")
def tg_delete_rule(rule_id: int):
    with get_db() as conn:
        conn.execute("DELETE FROM tg_rules WHERE id = ?", (rule_id,))
    return {"ok": True}
# ==== TG-END ====


try:
    APP_BUILD = hashlib.sha256(Path(__file__).read_bytes()).hexdigest()[:12]
except Exception:
    APP_BUILD = datetime.now().strftime("%Y%m%d%H%M%S")


ACTIVE_DEFAULT = {"on": True, "start": "08:00", "end": "23:30"}


def _active_map() -> dict:
    try:
        d = json.loads(get_setting("account_active_hours", "{}") or "{}")
        return d if isinstance(d, dict) else {}
    except ValueError:
        return {}


def _norm_hhmm(v, default):
    m = re.fullmatch(r"(\d{1,2}):(\d{2})", str(v or "").strip()[:5])
    if not m or int(m.group(1)) > 23 or int(m.group(2)) > 59:
        return default
    return f"{int(m.group(1)):02d}:{m.group(2)}"


def account_active(key: str) -> dict:
    """活跃时段 per account (key = account name, or 'tg:<chat_id>' for Telegram targets)."""
    m = _active_map()
    v = m.get(key)
    if v is None:
        v = next((x for k, x in m.items() if k.lower() == (key or "").lower()), None)
    v = v if isinstance(v, dict) else ACTIVE_DEFAULT
    return {"on": bool(v.get("on", True)), "start": _norm_hhmm(v.get("start"), "08:00"), "end": _norm_hhmm(v.get("end"), "23:30")}


def account_window(key: str) -> tuple:
    migrate_active_hours()
    a = account_active(key)
    return (a["start"], a["end"]) if a["on"] else ("00:00", "23:59")


def apply_account_window(conn, key: str, a_s: str, a_e: str):
    if key.startswith("tg:"):
        conn.execute("UPDATE tg_rules SET active_start = ?, active_end = ? WHERE chat_id = ?", (a_s, a_e, key[3:]))
    else:
        conn.execute("UPDATE watch_rules SET active_start = ?, active_end = ? WHERE lower(account) = lower(?)", (a_s, a_e, key))


def migrate_active_hours():
    """First run: copy each account's existing rule hours into the account setting."""
    m = _active_map()
    changed = False
    with get_db() as conn:
        rows = [("", r["account"], r["active_start"], r["active_end"]) for r in conn.execute(
            "SELECT account, active_start, active_end FROM watch_rules WHERE COALESCE(schedule_mode, 'interval') = 'interval' ORDER BY enabled DESC, id")]
        try:
            rows += [("tg:", r["chat_id"], r["active_start"], r["active_end"]) for r in conn.execute(
                "SELECT chat_id, active_start, active_end FROM tg_rules WHERE COALESCE(schedule_mode, 'interval') = 'interval' ORDER BY enabled DESC, id")]
        except sqlite3.OperationalError:
            pass
        for prefix, name, a_s, a_e in rows:
            key = prefix + name
            if key in m or any(k.lower() == key.lower() for k in m):
                continue
            a_s, a_e = _norm_hhmm(a_s, "00:00"), _norm_hhmm(a_e, "23:59")
            m[key] = {"on": not (a_s == "00:00" and a_e == "23:59"), "start": a_s if a_s != "00:00" or a_e != "23:59" else "08:00",
                      "end": a_e if a_s != "00:00" or a_e != "23:59" else "23:30"}
            changed = True
        if changed:
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('account_active_hours', ?)", (json.dumps(m, ensure_ascii=False),))
    return m


@app.get("/api/account-active-hours")
def api_account_active_hours():
    m = migrate_active_hours()
    return {k: account_active(k) for k in m}


@app.put("/api/account-active-hours")
def api_set_account_active_hours(payload: dict = Body(...)):
    key = str(payload.get("key") or "").strip()
    if not key:
        raise HTTPException(status_code=400, detail="缺少账号")
    start, end = _norm_hhmm(payload.get("start"), ""), _norm_hhmm(payload.get("end"), "")
    if not start or not end:
        raise HTTPException(status_code=400, detail="时间格式应为 HH:MM")
    migrate_active_hours()
    m = _active_map()
    for k in [k for k in m if k.lower() == key.lower() and k != key]:
        m.pop(k)
    m[key] = {"on": bool(payload.get("on", True)), "start": start, "end": end}
    with get_db() as conn:
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES ('account_active_hours', ?)", (json.dumps(m, ensure_ascii=False),))
        apply_account_window(conn, key, *((start, end) if m[key]["on"] else ("00:00", "23:59")))
    return {"ok": True, "key": key, **account_active(key)}


@app.get("/api/build")
def api_build():
    return {"build": APP_BUILD}


CONTENT_MEDIA_DIR = DATA_DIR / "content-media"
CONTENT_MEDIA_LIMIT = 512 * 1024 * 1024


class ContentTarget(BaseModel):
    account: str = Field(min_length=1, max_length=100)
    content: Optional[str] = Field(default=None, max_length=30000)
    scheduled_at: Optional[str] = Field(default=None, max_length=40)
    media: Optional[str] = Field(default=None, max_length=4096)


class ContentDraft(BaseModel):
    title: str = Field(default="", max_length=160)
    content: str = Field(default="", max_length=30000)
    media: str = Field(default="", max_length=4096)
    category_id: Optional[int] = None
    cooldown_days: int = Field(default=7, ge=1, le=365)
    repeat_limit: int = Field(default=0, ge=0, le=50)
    targets: list[ContentTarget] = Field(default_factory=list, max_length=50)
    version: int = 0


class ContentDecision(BaseModel):
    action: Literal["submit", "withdraw", "approve", "return", "archive"]
    version: int
    note: str = Field(default="", max_length=2000)


class ContentCategory(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    time: str = Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")
    weekdays: list[int] = Field(min_length=1, max_length=7)
    enabled: bool = True
    version: int = 0


def content_accounts() -> dict:
    cfg = get_buffer_settings()
    platforms = {name: cfg["channel_platforms"].get(name, "x") for name in cfg["channel_map"]}
    platforms.update({name: "bsky" for name in get_bsky_accounts()})
    return platforms


def content_media_file(ref: str) -> tuple[Path, str]:
    if ref.startswith("upload:"):
        token = ref.removeprefix("upload:")
        if re.fullmatch(r"[a-f0-9]{32}\.[a-z0-9]+", token):
            candidate = (CONTENT_MEDIA_DIR / token).resolve()
            if candidate.is_relative_to(CONTENT_MEDIA_DIR.resolve()) and candidate.is_file() and candidate.suffix in MEDIA_EXTS:
                return candidate, candidate.name
        raise HTTPException(400, "找不到上传的素材")
    return _resolve_nas_media_file(ref)


def content_variants(data: ContentDraft, platforms: dict, now: datetime, require_future: bool) -> list[tuple]:
    if not data.title.strip() or not data.targets:
        raise HTTPException(400, "请填写草稿标题并选择至少一个目标账号")
    variants = []
    accounts = set()
    media_cache = {}
    for target in data.targets:
        if target.account not in platforms or target.account in accounts:
            raise HTTPException(400, f"目标账号未连接或重复：{target.account}")
        accounts.add(target.account)
        text = (data.content if target.content is None else target.content).strip()
        ref = (data.media if target.media is None else target.media).strip()
        if ref and ref not in media_cache:
            try:
                path, _ = content_media_file(ref)
            except HTTPException as exc:
                raise HTTPException(400, f"{target.account}：{exc.detail}") from exc
            fingerprint = compute_file_sha256_simple(path)
            if not fingerprint:
                raise HTTPException(400, f"无法读取素材：{target.account}")
            media_cache[ref] = (path, fingerprint, path.name)
        path, fingerprint, name = media_cache[ref] if ref else (None, None, None)
        error = buffer_media_error(platforms[target.account], path.suffix.lower() if path else "")
        if error or (not text and not path):
            raise HTTPException(400, f"{target.account}：{error or '请填写文案或选择素材'}")
        scheduled = parse_iso(target.scheduled_at)
        if data.category_id is None and (not scheduled or (require_future and scheduled <= now)):
            raise HTTPException(400, f"请为 {target.account} 选择未来的发布时间")
        variants.append((target.account, platforms[target.account], text, str(path) if path else None, fingerprint, name, scheduled))
    return variants


def content_enqueue(conn, draft, variants: list[tuple], now: datetime, slot: Optional[datetime] = None):
    run = draft["run_count"] + 1
    stamp = now.isoformat(timespec="seconds")
    for account, platform, text, path, fingerprint, name, scheduled in variants:
        when = (slot or scheduled).isoformat(timespec="seconds")
        post_id = conn.execute(
            """INSERT INTO posts (account, content, image_path, sha256, file_name, scheduled_at, created_at, platform)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            (account, text, path, fingerprint, name, when, stamp, platform),
        ).lastrowid
        conn.execute(
            "INSERT INTO content_deliveries (draft_id, run, post_id, account) VALUES (?, ?, ?, ?)",
            (draft["id"], run, post_id, account),
        )
    conn.execute(
        "UPDATE content_drafts SET run_count = ?, last_queued = ?, schedule_error = NULL WHERE id = ?",
        (run, stamp, draft["id"]),
    )


CONTENT_BUFFER_STATUS_QUERY = """
query ContentPostStatus($id: PostId!) {
  post(input: {id: $id}) { id status sentAt externalLink error { message } }
}
"""


def content_confirm_buffer():
    now = datetime.now(TZ)
    cutoff = (now - timedelta(minutes=5)).isoformat(timespec="seconds")
    with get_db() as conn:
        rows = conn.execute(
            """SELECT cd.post_id, p.account, p.buffer_post_id FROM content_deliveries cd
               JOIN posts p ON p.id = cd.post_id
               WHERE cd.published_at IS NULL AND (cd.checked_at IS NULL OR cd.checked_at <= ?)
                 AND p.buffer_post_id IS NOT NULL AND p.connector = 'buffer' AND p.status = 'sent'
               ORDER BY cd.checked_at, cd.post_id LIMIT 10""", (cutoff,),
        ).fetchall()
    stamp = now.isoformat(timespec="seconds")
    for row in rows:
        config = get_buffer_settings(row["account"])
        post = {}
        if config["api_key"]:
            try:
                result = buffer_graphql(CONTENT_BUFFER_STATUS_QUERY, {"id": row["buffer_post_id"]}, config["api_key"])
                post = result.get("post") or {}
            except RuntimeError:
                pass
        status = post.get("status")
        sent_at = parse_iso(post.get("sentAt")) if status == "sent" else None
        message = (post.get("error") or {}).get("message")
        with get_db() as conn:
            conn.execute(
                """UPDATE content_deliveries
                   SET checked_at = ?, remote_status = COALESCE(?, remote_status),
                       remote_error = CASE WHEN ? IS NOT NULL THEN ? ELSE remote_error END,
                       published_at = COALESCE(?, published_at)
                   WHERE post_id = ? AND published_at IS NULL""",
                (stamp, status, status, message, (sent_at or now).isoformat(timespec="seconds") if status == "sent" else None, row["post_id"]),
            )
            url = post.get("externalLink")
            if status == "sent" and url and url.startswith(("https://", "http://")):
                conn.execute("UPDATE posts SET tweet_url = ? WHERE id = ? AND buffer_post_id = ?", (url, row["post_id"], row["buffer_post_id"]))


async def content_confirm_job():
    await asyncio.to_thread(content_confirm_buffer)


def content_category_tick(now: Optional[datetime] = None):
    now = now or datetime.now(TZ)
    with get_db() as conn:
        categories = conn.execute("SELECT * FROM content_categories WHERE enabled = 1").fetchall()
    if not categories:
        return
    platforms = content_accounts()
    paused = paused_accounts()
    for category in categories:
        hour, minute = map(int, category["time"].split(":"))
        slot = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        slot_key = slot.date().isoformat()
        if not timedelta(0) <= now - slot < timedelta(minutes=5) or now.weekday() not in json.loads(category["weekdays"]):
            continue
        if category["last_slot"] == slot_key:
            continue
        with get_db() as conn:
            drafts = conn.execute(
                """SELECT d.*, (SELECT MAX(cd.published_at) FROM content_deliveries cd
                     WHERE cd.draft_id = d.id AND cd.run = d.run_count) AS latest_published
                   FROM content_drafts d WHERE d.category_id = ? AND d.status = 'approved'
                   AND (d.run_count = 0 OR (d.run_count <= d.repeat_limit AND NOT EXISTS (
                     SELECT 1 FROM content_deliveries cd WHERE cd.draft_id = d.id AND cd.run = d.run_count
                       AND (cd.published_at IS NULL OR cd.published_at > ?)
                   )))
                   ORDER BY d.run_count, d.last_queued, d.id""",
                (category["id"], now.isoformat(timespec="seconds")),
            ).fetchall()
        for draft in drafts:
            data = ContentDraft.model_validate_json(draft["body"])
            latest = parse_iso(draft["latest_published"])
            if latest and now - latest < timedelta(days=data.cooldown_days):
                continue
            if any(target.account.lower() in paused for target in data.targets):
                continue
            try:
                variants = content_variants(data, platforms, now, require_future=False)
            except HTTPException as exc:
                with get_db() as conn:
                    conn.execute(
                        "UPDATE content_drafts SET schedule_error = ? WHERE id = ? AND version = ?",
                        (exc.detail, draft["id"], draft["version"]),
                    )
                continue
            with get_db() as conn:
                conn.execute("BEGIN IMMEDIATE")
                current = conn.execute("SELECT * FROM content_categories WHERE id = ?", (category["id"],)).fetchone()
                if not current["enabled"] or current["version"] != category["version"] or current["last_slot"] == slot_key:
                    break
                current_draft = conn.execute("SELECT * FROM content_drafts WHERE id = ?", (draft["id"],)).fetchone()
                if current_draft["version"] != draft["version"] or current_draft["run_count"] != draft["run_count"]:
                    continue
                content_enqueue(conn, draft, variants, now, slot)
                conn.execute("UPDATE content_categories SET last_slot = ? WHERE id = ?", (slot_key, category["id"]))
                break


async def content_schedule_job():
    await asyncio.to_thread(content_category_tick)


def content_get_draft(conn, draft_id: int, user: dict, version: int):
    row = conn.execute("SELECT * FROM content_drafts WHERE id = ?", (draft_id,)).fetchone()
    if not row or (row["author_id"] != user["id"] and user["role"] != "admin"):
        raise HTTPException(404, "找不到草稿")
    if row["version"] != version:
        raise HTTPException(409, "草稿已更新，请重新加载")
    return row


@app.get("/api/content")
def content_index(request: WebRequest):
    user = request.state.user
    admin = user["role"] == "admin"
    with get_db() as conn:
        categories = [dict(row) for row in conn.execute("SELECT * FROM content_categories ORDER BY name")]
        drafts = []
        for row in conn.execute(
            """SELECT d.*, u.username AS author FROM content_drafts d LEFT JOIN users u ON d.author_id = u.id
               WHERE (? OR d.author_id = ?) ORDER BY d.status = 'review' DESC, d.updated_at DESC, d.id DESC""",
            (admin, user["id"]),
        ):
            draft = dict(row)
            draft["data"] = json.loads(draft.pop("body"))
            draft["deliveries"] = [dict(delivery) for delivery in conn.execute(
                """SELECT cd.post_id, cd.account, CASE
                       WHEN cd.published_at IS NOT NULL THEN 'published'
                       WHEN cd.remote_status = 'error' THEN 'platform_failed'
                       WHEN p.connector = 'buffer' AND p.status = 'sent' THEN 'buffer_accepted'
                       ELSE COALESCE(p.status, 'removed') END AS status,
                       p.scheduled_at, COALESCE(cd.remote_error, p.error_msg) AS error_msg, p.tweet_url
                   FROM content_deliveries cd LEFT JOIN posts p ON p.id = cd.post_id
                   WHERE cd.draft_id = ? AND cd.run = ? ORDER BY cd.post_id""",
                (row["id"], row["run_count"]),
            )]
            drafts.append(draft)
    return {"categories": categories, "drafts": drafts, "accounts": content_accounts(), "admin": admin, "timezone": TZ.key}


@app.get("/api/content/media")
def content_preview_media(ref: str):
    path, _ = content_media_file(ref)
    return FileResponse(path, media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream")


@app.post("/api/content/media")
def content_upload(media: UploadFile = File(...)):
    suffix = Path(media.filename or "").suffix.lower()
    if suffix not in MEDIA_EXTS:
        raise HTTPException(400, "不支持的媒体文件格式")
    if media.size is not None and not 0 < media.size <= CONTENT_MEDIA_LIMIT:
        raise HTTPException(413, "素材必须小于或等于 512 MB，且不能为空")
    CONTENT_MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    token = uuid.uuid4().hex + suffix
    path = CONTENT_MEDIA_DIR / token
    written = 0
    try:
        with path.open("xb") as output:
            while chunk := media.file.read(1024 * 1024):
                written += len(chunk)
                if written > CONTENT_MEDIA_LIMIT:
                    raise HTTPException(413, "素材必须小于或等于 512 MB，且不能为空")
                output.write(chunk)
        if not written:
            raise HTTPException(400, "素材不能为空")
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return {"ref": "upload:" + token, "name": Path(media.filename).name}


@app.put("/api/content/categories/{category_id}")
def content_save_category(category_id: int, data: ContentCategory, request: WebRequest):
    if request.state.user["role"] != "admin":
        raise HTTPException(403, "仅管理员可管理主题排期")
    if category_id < 0 or not data.name.strip() or any(day not in range(7) for day in data.weekdays):
        raise HTTPException(400, "请输入主题名称并选择有效的发布日")
    values = (data.name.strip(), data.time, json.dumps(sorted(set(data.weekdays))), data.enabled)
    with get_db() as conn:
        try:
            if category_id:
                if not conn.execute(
                    """UPDATE content_categories SET name = ?, time = ?, weekdays = ?, enabled = ?, version = version + 1
                       WHERE id = ? AND version = ?""", (*values, category_id, data.version),
                ).rowcount:
                    raise HTTPException(409, "主题已更新，请重新加载")
            else:
                category_id = conn.execute(
                    "INSERT INTO content_categories (name, time, weekdays, enabled) VALUES (?, ?, ?, ?)", values,
                ).lastrowid
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, "主题名称已存在") from exc
    return {"id": category_id}


@app.put("/api/content/drafts/{draft_id}")
def content_save_draft(draft_id: int, data: ContentDraft, request: WebRequest):
    user = request.state.user
    body = data.model_dump_json(exclude={"version"})
    stamp = datetime.now(TZ).isoformat(timespec="seconds")
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if data.category_id is not None and not conn.execute(
            "SELECT 1 FROM content_categories WHERE id = ?", (data.category_id,),
        ).fetchone():
            raise HTTPException(400, "找不到主题")
        if draft_id:
            draft = content_get_draft(conn, draft_id, user, data.version)
            if draft["status"] not in {"draft", "returned"}:
                raise HTTPException(409, "只能编辑草稿或退回的内容")
            conn.execute(
                "UPDATE content_drafts SET body = ?, category_id = ?, repeat_limit = ?, updated_at = ?, version = version + 1 WHERE id = ?",
                (body, data.category_id, data.repeat_limit, stamp, draft_id),
            )
        else:
            draft_id = conn.execute(
                "INSERT INTO content_drafts (author_id, body, category_id, repeat_limit, updated_at) VALUES (?, ?, ?, ?, ?)",
                (user["id"], body, data.category_id, data.repeat_limit, stamp),
            ).lastrowid
    return {"id": draft_id}


@app.post("/api/content/drafts/{draft_id}/decision")
def content_decide(draft_id: int, data: ContentDecision, request: WebRequest):
    user = request.state.user
    if data.action in {"approve", "return"} and user["role"] != "admin":
        raise HTTPException(403, "仅管理员可审核草稿")
    new_status = {
        "submit": "review", "withdraw": "draft", "approve": "approved", "return": "returned", "archive": "archived",
    }[data.action]
    allowed = {
        "submit": {"draft", "returned"}, "withdraw": {"review"}, "approve": {"review"},
        "return": {"review"}, "archive": {"draft", "returned", "approved"},
    }[data.action]
    now = datetime.now(TZ)
    # Expensive media reads run before the write transaction. The version is checked again before enqueueing.
    if data.action in {"submit", "approve"}:
        with get_db() as conn:
            snapshot = content_get_draft(conn, draft_id, user, data.version)
        if snapshot["status"] not in allowed:
            raise HTTPException(409, "当前草稿状态不允许此操作")
        work = ContentDraft.model_validate_json(snapshot["body"])
        variants = content_variants(work, content_accounts(), now, require_future=True)
    with get_db() as conn:
        conn.execute("BEGIN IMMEDIATE")
        draft = content_get_draft(conn, draft_id, user, data.version)
        if draft["status"] not in allowed:
            raise HTTPException(409, "当前草稿状态不允许此操作")
        if data.action == "approve" and draft["category_id"] is None:
            now = datetime.now(TZ)
            if any(variant[-1] <= now for variant in variants):
                raise HTTPException(400, "发布时间已过，请退回草稿并调整排期")
            content_enqueue(conn, draft, variants, now)
        note = data.note.strip() if data.action in {"approve", "return"} else draft["review_note"]
        conn.execute(
            """UPDATE content_drafts SET status = ?, review_note = ?, updated_at = ?, version = version + 1
               WHERE id = ?""",
            (new_status, note, now.isoformat(timespec="seconds"), draft_id),
        )
    return {"status": new_status}


@functools.lru_cache(maxsize=None)
def render_index(lang: str) -> str:
    options = "".join(
        f'<option value="{html.escape(code)}"{" selected" if code == lang else ""}>{html.escape(meta["name"])}</option>'
        for code, meta in LANGUAGES.items()
    )
    page = translate_ui(_index_source(), lang)
    return (page.replace("__UI_LANG__", html.escape(lang))
                .replace("__LANG_OPTIONS__", options)
                .replace("__APP_BUILD__", APP_BUILD))


@app.get("/", response_class=HTMLResponse)
def index(request: WebRequest):
    lang = request_lang(request)
    response = HTMLResponse(render_index(lang))
    if match_lang(request.query_params.get("lang")):
        response.set_cookie(LANG_COOKIE, lang, max_age=365 * 86400, samesite="lax")
    return response


def _index_source() -> str:
    return r"""<!doctype html>
<html lang="__UI_LANG__">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AutoSocial</title>
<style>
  :root {
    --bg:#f6f7f9; --panel:#fff; --line:#e6e8ec; --line2:#f0f1f4;
    --text:#111827; --text2:#4b5563; --muted:#8a93a3;
    --accent:#2563eb; --accent-soft:#eef3ff; --accent-ink:#1d4ed8;
    --ok:#15803d; --ok-soft:#e8f6ee; --warn:#b45309; --warn-soft:#fff6e5;
    --bad:#c0262d; --bad-soft:#fdecec;
    --r:10px; --r-sm:7px; --shadow:0 1px 2px rgba(16,24,40,.05);
    --nav-w:216px;
  }
  * { box-sizing:border-box; }
  [hidden] { display:none !important; }
  html { scroll-behavior:smooth; }
  body { font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Segoe UI","Microsoft YaHei",sans-serif; background:var(--bg); color:var(--text); margin:0; font-size:14px; line-height:1.5; -webkit-font-smoothing:antialiased; }
  a { color:var(--accent); text-decoration:none; }
  a:hover { text-decoration:underline; }
  code { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12.5px; background:var(--line2); padding:1px 6px; border-radius:5px; word-break:break-all; }

  /* ---------- shell ---------- */
  .shell { display:flex; min-height:100vh; }
  .sidenav { width:var(--nav-w); flex:0 0 var(--nav-w); background:#0f172a; color:#cbd5e1; position:sticky; top:0; height:100vh; display:flex; flex-direction:column; padding:18px 12px; }
  .brand { display:flex; align-items:center; gap:10px; padding:4px 8px 18px; color:#fff; }
  .brand-logo { width:30px; height:30px; border-radius:8px; background:linear-gradient(135deg,#3b82f6,#6366f1); display:flex; align-items:center; justify-content:center; font-weight:800; font-size:15px; }
  .brand-name { font-weight:700; font-size:15px; line-height:1.2; }
  .brand-sub { font-size:11px; color:#94a3b8; }
  .nav-group { font-size:11px; color:#64748b; padding:14px 10px 6px; letter-spacing:.04em; }
  .nav-item { display:flex; align-items:center; gap:10px; width:100%; background:transparent; color:#cbd5e1; border:0; padding:8px 10px; border-radius:8px; font-size:14px; cursor:pointer; text-align:left; }
  .nav-item:hover { background:rgba(255,255,255,.06); color:#fff; opacity:1; }
  .nav-item.active { background:rgba(59,130,246,.18); color:#fff; font-weight:600; }
  .nav-item .ico { width:18px; text-align:center; opacity:.85; }
  .nav-item .nbadge { margin-left:auto; font-size:11px; font-weight:700; padding:0 7px; border-radius:99px; background:#334155; color:#e2e8f0; line-height:18px; }
  .nav-item .nbadge.bad { background:#dc2626; color:#fff; }
  .nav-foot { margin-top:auto; font-size:11.5px; color:#64748b; padding:10px; }
  .lang-switch { display:flex; align-items:center; gap:6px; margin-bottom:8px; }
  .lang-switch select { flex:1; min-width:0; font-size:12px; padding:3px 6px; }
  .main { flex:1; min-width:0; display:flex; flex-direction:column; }
  .topbar { position:sticky; top:0; z-index:20; background:rgba(246,247,249,.92); backdrop-filter:blur(8px); border-bottom:1px solid var(--line); padding:14px 28px; display:flex; align-items:center; gap:16px; }
  .topbar h1 { font-size:19px; margin:0; font-weight:700; white-space:nowrap; }
  .topbar .clock { color:var(--muted); font-size:12.5px; }
  .topbar .spacer { flex:1; }
  .content { padding:22px 28px 60px; max-width:none; width:100%; }
  .page-desc { color:var(--text2); margin:-6px 0 16px; font-size:13px; }

  /* ---------- cards ---------- */
  .card { background:var(--panel); border:1px solid var(--line); border-radius:var(--r); padding:18px 20px; box-shadow:var(--shadow); margin-bottom:16px; }
  .card-h { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:14px; }
  .card-h h2, .card-h h3 { font-size:15px; margin:0; font-weight:650; }
  .card-h .sub { color:var(--muted); font-size:12.5px; }
  .card-h .actions { margin-left:auto; display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  .step { display:inline-flex; width:22px; height:22px; border-radius:99px; background:var(--accent-soft); color:var(--accent-ink); font-size:12px; font-weight:700; align-items:center; justify-content:center; }
  .grid2 { display:grid; grid-template-columns:repeat(2,minmax(0,1fr)); gap:16px; }
  .grid2 > .card { margin-bottom:0; }
  details.card > summary { cursor:pointer; list-style:none; font-weight:650; font-size:15px; display:flex; align-items:center; gap:8px; }
  details.card > summary::-webkit-details-marker { display:none; }
  details.card > summary::before { content:'▸'; color:var(--muted); transition:transform .15s; }
  details.card[open] > summary::before { transform:rotate(90deg); }
  details.card[open] > summary { margin-bottom:14px; }
  details.card > summary .sub { font-weight:400; color:var(--muted); font-size:12.5px; }

  /* ---------- KPI ---------- */
  .kpis { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:12px; margin-bottom:16px; }
  .kpi { background:var(--panel); border:1px solid var(--line); border-radius:var(--r); padding:14px 16px; box-shadow:var(--shadow); }
  .kpi .k-label { color:var(--muted); font-size:12.5px; }
  .kpi .k-val { font-size:24px; font-weight:700; margin-top:2px; font-variant-numeric:tabular-nums; }
  .kpi .k-sub { color:var(--muted); font-size:12px; }
  .kpi.bad .k-val { color:var(--bad); }
  .kpi.click { cursor:pointer; }
  .kpi.click:hover { border-color:#c7d2fe; }

  /* ---------- forms ---------- */
  .fgrid { display:grid; grid-template-columns:repeat(auto-fill,minmax(210px,1fr)); gap:12px 16px; }
  .field { display:flex; flex-direction:column; gap:5px; font-size:13px; color:var(--text2); min-width:0; }
  .field > .lbl { font-weight:550; color:var(--text2); }
  .field .hint { color:var(--muted); font-size:12px; }
  .field.wide { grid-column:1 / -1; }
  .inline { display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
  .inline > input, .inline > select { flex:1; min-width:0; }
  .row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-top:12px; }
  label { font-size:13px; color:var(--text2); }
  input[type=datetime-local], input[type=date], input[type=time], input[type=number], input[type=text], input[type=password], input[type=search], select, textarea {
    font:inherit; font-size:14px; color:var(--text); padding:8px 10px; border:1px solid #d5d9e0; border-radius:var(--r-sm); background:#fff; outline:none; transition:border-color .12s, box-shadow .12s; max-width:100%;
  }
  input:focus, select:focus, textarea:focus { border-color:var(--accent); box-shadow:0 0 0 3px rgba(37,99,235,.15); }
  input[readonly] { background:#f8fafc; }
  textarea { width:100%; resize:vertical; min-height:96px; line-height:1.55; }
  input[type=file] { font-size:13px; }
  .file-drop { display:flex; gap:10px; flex-wrap:wrap; align-items:center; padding:14px; border:1.5px dashed #cfd6e2; border-radius:var(--r); background:#fafbfd; }
  .file-btn { position:relative; overflow:hidden; display:inline-flex; align-items:center; gap:6px; background:#fff; border:1px solid #d5d9e0; border-radius:var(--r-sm); padding:8px 14px; cursor:pointer; font-weight:550; color:var(--text); font-size:14px; }
  .file-btn:hover { border-color:var(--accent); color:var(--accent-ink); }
  .file-btn input { position:absolute; inset:0; opacity:0; cursor:pointer; }
  .counter { text-align:right; color:var(--muted); font-size:12px; margin-top:4px; }
  .counter.over { color:var(--bad); font-weight:600; }

  /* ---------- buttons ---------- */
  button { font:inherit; font-size:14px; font-weight:550; background:var(--accent); color:#fff; border:1px solid var(--accent); padding:8px 15px; border-radius:var(--r-sm); cursor:pointer; white-space:nowrap; transition:background .12s, border-color .12s, opacity .12s; }
  button:hover { background:var(--accent-ink); border-color:var(--accent-ink); }
  button:disabled { opacity:.45; cursor:not-allowed; }
  button.sec { background:#fff; color:var(--text); border-color:#d5d9e0; }
  button.sec:hover { background:#f6f7f9; border-color:#c2c8d2; }
  button.ghost { background:transparent; color:var(--text2); border-color:transparent; }
  button.ghost:hover { background:var(--line2); color:var(--text); }
  button.del { background:#fff; color:var(--bad); border-color:#f3c9cb; padding:5px 10px; font-size:12.5px; }
  button.del:hover { background:var(--bad-soft); border-color:#eaa9ac; }
  button.sm, .tbl button { padding:4px 10px; font-size:12.5px; }
  button.lg { padding:10px 22px; font-size:15px; }
  .btn-group { display:inline-flex; gap:6px; flex-wrap:wrap; }

  /* ---------- badges ---------- */
  .badge { padding:2px 9px; border-radius:99px; font-size:12px; font-weight:600; display:inline-flex; align-items:center; gap:5px; line-height:20px; white-space:nowrap; }
  .ok { background:var(--ok-soft); color:var(--ok); }
  .warn { background:var(--bad-soft); color:var(--bad); }
  .badge.gray { background:var(--line2); color:var(--text2); }
  .badge.blue { background:var(--accent-soft); color:var(--accent-ink); }
  .acc-tag { background:var(--accent-soft); color:var(--accent-ink); padding:2px 8px; border-radius:6px; font-size:12px; font-weight:600; white-space:nowrap; display:inline-flex; align-items:center; gap:5px; }
  .acc-tag.acc-bsky { background:#e0f2fe; color:#0369a1; }
  .acc-tag.acc-x { background:#f3f4f6; color:#111827; }
  .plat-ico { width:13px; height:13px; flex-shrink:0; display:inline-block; }
  .dot { width:7px; height:7px; border-radius:99px; display:inline-block; background:currentColor; }
  .muted { color:var(--muted); font-size:12.5px; }

  /* ---------- tables ---------- */
  .tbl-wrap { overflow-x:auto; border:1px solid var(--line); border-radius:var(--r); background:#fff; }
  table { width:100%; border-collapse:collapse; font-size:13.5px; }
  th { text-align:left; padding:9px 12px; background:#f9fafb; color:var(--text2); font-weight:600; font-size:12.5px; border-bottom:1px solid var(--line); white-space:nowrap; position:sticky; top:0; }
  td { text-align:left; padding:10px 12px; border-bottom:1px solid var(--line2); vertical-align:top; }
  tbody tr:last-child td { border-bottom:0; }
  tbody tr:hover td { background:#fbfcfe; }
  td.num, th.num { text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }
  .ap-summary { background:var(--accent-soft); color:var(--accent-ink); border-radius:10px; padding:10px 14px; margin:12px 0; font-size:13px; line-height:1.6; white-space:pre-wrap; }
  #apRows textarea { width:100%; min-height:64px; font-size:12.5px; }
  #apRows input[type=datetime-local] { font-size:12.5px; padding:4px 6px; }
  #apRows tr.off { opacity:.45; }
  table.heat { border-collapse:separate; border-spacing:2px; width:100%; font-size:11px; }
  table.heat th { color:var(--muted); font-weight:500; padding:2px; text-align:center; }
  table.heat td { height:30px; min-width:26px; border-radius:4px; text-align:center; vertical-align:middle; color:var(--text2); position:relative; }
  table.heat td.hot { color:#fff; }
  table.heat td small { font-size:9.5px; opacity:.8; }
  table.heat td.top { outline:2px solid #f59e0b; outline-offset:-2px; }
  .cal { display:grid; gap:4px; font-size:12px; overflow-x:auto; }
  .cal .h { font-weight:600; color:var(--text2); padding:4px 6px; position:sticky; top:0; }
  .cal .h.today { color:var(--accent-ink); }
  .cal .acc { padding:6px; font-weight:600; display:flex; align-items:flex-start; }
  .cal .cell { background:var(--line2); border-radius:8px; padding:5px; min-height:42px; display:flex; flex-wrap:wrap; gap:3px; align-content:flex-start; }
  .cal .chip { padding:1px 5px; border-radius:5px; font-variant-numeric:tabular-nums; cursor:default; white-space:nowrap; }
  .cal .chip.post { background:var(--accent); color:#fff; }
  .cal .chip.rule { border:1px dashed var(--accent); color:var(--accent-ink); background:var(--panel); }
  .cal .cnt { width:100%; color:var(--muted); font-size:11px; }
  .acc-grid { display:grid; grid-template-columns:repeat(auto-fill, minmax(360px, 1fr)); gap:16px; }
  .acc-card { background:var(--panel); border:1px solid var(--line); border-radius:var(--r); box-shadow:var(--shadow); padding:16px 18px; display:flex; flex-direction:column; gap:12px; }
  .acc-card.bad { border-color:#f3b4b7; }
  .acc-card.warnb { border-color:#f5d08a; }
  .acc-head { display:flex; align-items:center; gap:12px; }
  .acc-ava { width:44px; height:44px; border-radius:50%; background:var(--line2); object-fit:cover; flex:none; display:flex; align-items:center; justify-content:center; font-weight:700; color:var(--text2); }
  .acc-head .nm { font-weight:700; font-size:15px; }
  .acc-head .sub2 { color:var(--muted); font-size:12px; }
  .acc-head a { color:inherit; text-decoration:none; }
  .acc-head .badge { margin-left:auto; }
  .badge.purple { background:#f1e8ff; color:#6d28d9; }
  .cal .chip.ai { background:#7c3aed; color:#fff; }
  .badge.amber { background:var(--warn-soft); color:var(--warn); }
  .acc-alert { font-size:12.5px; padding:6px 10px; border-radius:8px; background:var(--bad-soft); color:var(--bad); }
  .acc-alert.amber { background:var(--warn-soft); color:var(--warn); }
  .acc-kpis { display:grid; grid-template-columns:repeat(4, 1fr); gap:6px; }
  .acc-kpis div { background:var(--line2); border-radius:8px; padding:6px 8px; }
  .acc-kpis b { display:block; font-size:17px; font-variant-numeric:tabular-nums; }
  .acc-kpis span { color:var(--muted); font-size:11.5px; }
  .acc-kpis .bad b { color:var(--bad); }
  .acc-meta { display:grid; grid-template-columns:auto 1fr; gap:3px 10px; font-size:12.5px; }
  .acc-meta dt { color:var(--muted); }
  .acc-meta dd { margin:0; }
  .acc-spark { display:flex; align-items:flex-end; gap:3px; height:34px; }
  .acc-spark i { flex:1; background:var(--accent); opacity:.75; border-radius:2px 2px 0 0; min-height:2px; }
  .acc-spark i.z { background:var(--line); opacity:1; }
  .acc-last { display:flex; gap:10px; align-items:flex-start; border-top:1px solid var(--line2); padding-top:10px; font-size:12.5px; }
  .acc-last .clamp { -webkit-line-clamp:2; }
  tr.just-added td { background:#fff8db; transition:background 1s; }
  .nav-item .ico { display:inline-flex; align-items:center; justify-content:center; }
  .nav-item.active .ico { opacity:1; color:#93c5fd; }
  .filters .sel-plat-wrap { flex:0 0 auto !important; }
  .filters select { max-width:240px; }
  .row-actions { display:flex; flex-wrap:wrap; gap:6px; align-items:center; max-width:230px; }
  .row-actions .links { display:flex; gap:2px; align-items:center; }
  code.path { white-space:normal; word-break:normal; overflow-wrap:normal; }
  .cal .acc { min-width:0; overflow:hidden; padding:8px 6px 6px 0; }
  .cal .acc .acc-link, .cal .acc .acc-tag { max-width:100%; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .cal-note { color:var(--muted); font-size:12px; margin-top:8px; }
  .switch { position:relative; display:inline-block; width:34px; height:19px; vertical-align:middle; margin-left:6px; cursor:pointer; }
  .switch input { opacity:0; width:0; height:0; position:absolute; }
  .switch .slider { position:absolute; inset:0; background:#cbd5e1; border-radius:99px; transition:background .15s; }
  .switch .slider::before { content:''; position:absolute; width:15px; height:15px; left:2px; top:2px; background:#fff; border-radius:50%; box-shadow:0 1px 2px rgba(0,0,0,.2); transition:transform .15s; }
  .switch input:checked + .slider { background:var(--accent); }
  .switch input:checked + .slider::before { transform:translateX(15px); }
  .switch input:focus-visible + .slider { outline:2px solid var(--accent); outline-offset:2px; }
  .times-off { opacity:.4; pointer-events:none; }
  .acc-active { display:flex; align-items:center; gap:6px; white-space:nowrap; }
  .acc-active .switch { margin-left:0; }
  .acc-active input[type=time] { padding:3px 6px; font-size:12.5px; width:112px; }
  .active-info { display:inline-block; padding:7px 10px; border:1px solid var(--line); border-radius:var(--r-sm); background:var(--line2); color:var(--text2); font-size:13px; }
  .seg { display:inline-flex; border:1px solid var(--line); border-radius:var(--r-sm); overflow:hidden; background:#fff; }
  .seg button { border:0; background:transparent; padding:4px 12px; font-size:12.5px; color:var(--text2); cursor:pointer; border-radius:0; }
  .seg button + button { border-left:1px solid var(--line); }
  .seg button.on { background:var(--accent); color:#fff; }
  .cal .h small { display:block; font-weight:400; color:var(--muted); font-size:10.5px; }
  .cal .cell.m { min-height:34px; align-items:center; justify-content:center; padding:3px; }
  .cal .mcount { display:inline-block; min-width:20px; text-align:center; padding:0 5px; border-radius:6px; background:var(--accent); color:#fff; font-size:11.5px; font-weight:600; cursor:default; }
  .cal .cell.m.empty-day { background:transparent; }
  .qfilter-card { position:sticky; top:58px; z-index:6; }
  .batchbar { display:flex; flex-wrap:wrap; align-items:center; gap:8px; padding:8px 12px; margin-bottom:10px; background:var(--line2); border-radius:10px; font-size:13px; }
  .batchbar .sep { width:1px; height:20px; background:var(--line); }
  .batchbar select { padding:4px 6px; font-size:12.5px; }
  .replace-panel { border:1px solid var(--line); border-radius:10px; padding:12px 14px; margin-bottom:12px; }
  .replace-panel .field.grow { flex:1; min-width:220px; }
  .replace-panel .field input { width:100%; }
  .rp-preview { margin-top:10px; max-height:420px; overflow:auto; font-size:12.5px; }
  .rp-item { border-top:1px solid var(--line2); padding:7px 0; display:grid; grid-template-columns:1fr 1fr; gap:12px; white-space:pre-wrap; overflow-wrap:anywhere; }
  .rp-item del { background:var(--bad-soft); color:var(--bad); text-decoration:line-through; }
  .rp-item ins { background:var(--ok-soft); color:var(--ok); text-decoration:none; }
  .rp-item .err { grid-column:span 2; color:var(--bad); }
  .clamp { display:-webkit-box; -webkit-line-clamp:3; -webkit-box-orient:vertical; overflow:hidden; white-space:pre-wrap; overflow-wrap:anywhere; }
  td[class^="status-"] { white-space:nowrap; }
  .thumb { position:relative; width:56px; height:56px; border-radius:8px; overflow:hidden; background:var(--line2); cursor:pointer; flex:none; }
  .thumb img { width:100%; height:100%; object-fit:cover; display:block; }
  .thumb .play { position:absolute; inset:auto 4px 4px auto; font-size:10px; color:#fff; background:rgba(0,0,0,.55); border-radius:4px; padding:0 4px; z-index:1; }
  .thumb.none { cursor:default; }
  .thumb.none::after { content:'无预览'; position:absolute; inset:0; display:flex; align-items:center; justify-content:center; font-size:11px; color:var(--muted); }
  .fp { font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:11.5px; color:var(--muted); cursor:pointer; margin-top:2px; }
  .fp:hover { color:var(--accent-ink); }
  .cand-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(300px,1fr)); gap:10px; }
  .cand { border:1px solid var(--line); border-radius:var(--r); padding:10px 12px; background:#fff; display:flex; flex-direction:column; gap:6px; transition:border-color .12s, box-shadow .12s; }
  .cand.sel { border-color:var(--accent); box-shadow:0 0 0 3px rgba(37,99,235,.12); }
  .cand.saved { opacity:.55; }
  .cand textarea { min-height:88px; font-size:13.5px; border-color:transparent; padding:4px 2px; background:transparent; }
  .cand textarea:focus { border-color:var(--accent); background:#fff; }
  .cand-foot { display:flex; align-items:center; gap:8px; font-size:12px; color:var(--muted); }
  .cand-foot .grow { flex:1; }
  #aiDrafts .row { padding:10px; border:1px solid var(--line); border-radius:var(--r); background:#fafbfd; margin:0 0 10px; }
  .status-pending { color:var(--accent-ink); font-weight:600; }
  .status-running { color:var(--warn); font-weight:600; }
  .status-sent { color:var(--ok); font-weight:600; }
  .status-failed { color:var(--bad); font-weight:600; }
  .status-deleted_on_x, .status-weekly { color:var(--muted); font-weight:600; }
  .empty { text-align:center; color:var(--muted); padding:28px 12px !important; }

  /* ---------- filter bar ---------- */
  .filters { display:flex; gap:8px; flex-wrap:wrap; align-items:center; margin-bottom:12px; }
  .filters select, .filters input { padding:6px 9px; font-size:13px; }
  .filters .grow { flex:1; min-width:180px; }
  .filters details { position:relative; }
  .filters details > summary { list-style:none; cursor:pointer; font-size:13px; padding:6px 11px; border:1px solid #d5d9e0; border-radius:var(--r-sm); background:#fff; color:var(--text2); user-select:none; }
  .filters details > summary::-webkit-details-marker { display:none; }
  .filters details[open] > summary { border-color:var(--accent); color:var(--accent-ink); }
  .filters .more { display:flex; gap:8px; flex-wrap:wrap; align-items:center; width:100%; padding:10px; margin-top:8px; background:#f9fafb; border:1px solid var(--line); border-radius:var(--r-sm); }
  .filters .count { margin-left:auto; color:var(--muted); font-size:12.5px; white-space:nowrap; }
  .chips { display:flex; gap:6px; flex-wrap:wrap; margin-bottom:12px; }
  .side-tabs { display:flex; gap:6px; flex-wrap:wrap; margin-bottom:10px; }
  .side-tab { background:#fff; color:var(--text2); border:1px solid #d5d9e0; padding:4px 12px; border-radius:99px; font-size:13px; font-weight:550; }
  .side-tab:hover { background:#f6f7f9; color:var(--text); border-color:#c2c8d2; }
  .side-tab.active { background:var(--text); color:#fff; border-color:var(--text); }

  /* ---------- pager ---------- */
  .pager { display:flex; align-items:center; gap:10px; justify-content:flex-end; padding:10px 2px 0; flex-wrap:wrap; }
  .pager select { padding:4px 6px; font-size:12.5px; }

  /* ---------- sticky submit ---------- */
  .submit-bar { position:sticky; bottom:0; z-index:10; display:flex; gap:12px; align-items:center; flex-wrap:wrap; background:rgba(255,255,255,.96); backdrop-filter:blur(6px); border:1px solid var(--line); border-radius:var(--r); padding:12px 16px; box-shadow:0 -4px 16px rgba(16,24,40,.06); }
  .submit-bar .summary { color:var(--text2); font-size:13px; }
  .submit-bar .spacer { flex:1; }

  /* ---------- overview lists ---------- */
  .list { display:flex; flex-direction:column; }
  .list-item { display:flex; gap:12px; align-items:flex-start; padding:10px 0; border-bottom:1px solid var(--line2); }
  .list-item:last-child { border-bottom:0; }
  .list-item .when { font-variant-numeric:tabular-nums; color:var(--text2); font-size:13px; white-space:nowrap; min-width:92px; }
  .list-item .body { flex:1; min-width:0; }
  .list-item .title { overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }
  .bars { display:flex; align-items:flex-end; gap:10px; height:120px; padding-top:8px; }
  .bar-col { flex:1; display:flex; flex-direction:column; align-items:center; gap:4px; font-size:12px; color:var(--muted); }
  .bar { width:100%; max-width:34px; border-radius:6px 6px 2px 2px; background:var(--accent); min-height:3px; }
  .bar.zero { background:var(--line); }
  .bar-col strong { color:var(--text); font-size:12.5px; }

  /* ---------- modal & toast ---------- */
  .modal-bg { position:fixed; inset:0; background:rgba(15,23,42,.5); display:none; align-items:center; justify-content:center; z-index:99; padding:16px; }
  .modal { background:#fff; border-radius:14px; max-width:980px; width:100%; max-height:90vh; overflow:auto; padding:20px 22px; box-shadow:0 20px 50px rgba(15,23,42,.3); }
  .modal h2 { font-size:16px; }
  .top { display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:12px; }
  .nas-item { display:flex; align-items:center; justify-content:space-between; padding:8px 12px; border-bottom:1px solid var(--line2); cursor:pointer; }
  .nas-item:hover { background:#f6f8fc; }
  .snap-box { border:1px solid var(--line); border-radius:var(--r); overflow:hidden; background:#f9fafb; min-height:320px; display:flex; align-items:center; justify-content:center; }
  .snap-box img { width:100%; height:auto; display:block; }
  #toastBox { position:fixed; right:20px; bottom:20px; z-index:200; display:flex; flex-direction:column; gap:8px; max-width:min(420px, calc(100vw - 40px)); }
  .toast { background:#111827; color:#fff; padding:11px 16px; border-radius:10px; font-size:13.5px; box-shadow:0 10px 30px rgba(0,0,0,.2); white-space:pre-wrap; overflow-wrap:anywhere; animation:tin .18s ease-out; border-left:4px solid #60a5fa; }
  .toast.error { border-left-color:#f87171; }
  .toast.success { border-left-color:#4ade80; }
  .toast.out { opacity:0; transform:translateY(6px); transition:all .25s; }
  @keyframes tin { from { opacity:0; transform:translateY(8px); } to { opacity:1; transform:none; } }
  pre.info { white-space:pre-wrap; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12.5px; background:#f8fafc; border:1px solid var(--line); border-radius:8px; padding:12px; max-height:60vh; overflow:auto; margin:0; }

  /* ---------- responsive ---------- */
  @media (max-width: 1080px) { .grid2 { grid-template-columns:1fr; } }
  @media (max-width: 860px) {
    .shell { flex-direction:column; }
    .sidenav { position:sticky; top:0; z-index:30; width:100%; height:auto; flex:none; flex-direction:row; align-items:center; padding:8px 10px; overflow-x:auto; gap:4px; }
    .brand { padding:0 8px 0 2px; }
    .brand-name, .brand-sub, .nav-group, .nav-foot { display:none; }
    .nav-item { width:auto; flex:none; padding:7px 10px; font-size:13px; }
    .nav-item .ico { display:none; }
    .topbar { position:static; padding:12px 14px; flex-wrap:wrap; gap:8px; }
    .topbar .clock { display:none; }
    .content { padding:14px 12px 60px; }
    .card { padding:14px; }
    .kpis { grid-template-columns:repeat(2,minmax(0,1fr)); }
    .fgrid { grid-template-columns:1fr; }
    td, th { padding:8px; }
    .hide-sm { display:none; }
  }
  /* TG-BEGIN */
  .tg-bar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin-bottom:10px; }
  .tg-grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(132px,1fr)); gap:10px; max-height:560px; overflow:auto; padding:2px; }
  .tg-tile { position:relative; border:1px solid var(--line2); border-radius:var(--r-sm); background:#fff; cursor:pointer; overflow:hidden; font-size:12px; }
  .tg-tile:hover { border-color:var(--accent); }
  .tg-tile.sel { border-color:var(--accent); box-shadow:0 0 0 2px rgba(59,130,246,.35); }
  .tg-tile .tg-th { width:100%; aspect-ratio:1; background:#eef2f7; display:flex; align-items:center; justify-content:center; font-size:30px; }
  .tg-tile .tg-th img { width:100%; height:100%; object-fit:cover; display:block; }
  .tg-tile .tg-nm { padding:5px 7px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
  .tg-tile .tg-ck { position:absolute; top:6px; left:6px; width:18px; height:18px; }
  .tg-tile .tg-tag { position:absolute; top:6px; right:6px; background:rgba(15,23,42,.75); color:#fff; border-radius:6px; padding:0 6px; font-size:11px; }
  .tg-tile .tg-tag.sent { background:#16a34a; }
  .tg-tile.dir .tg-th { font-size:38px; background:#f6f8fc; }
  .tg-progress { height:8px; background:var(--line2); border-radius:99px; overflow:hidden; margin:8px 0; }
  .tg-progress > div { height:100%; background:var(--accent); transition:width .4s; }
  /* TG-END */
  .acct-tags { display:flex; flex-wrap:wrap; gap:4px; align-items:center; }
  .acct-tag-chip { display:inline-flex; align-items:center; font-size:11px; line-height:1.2; padding:2px 7px; border-radius:999px; background:rgba(37,99,235,.09); color:#1d4ed8; border:1px solid rgba(37,99,235,.18); white-space:nowrap; }
  .acct-tag-add { display:inline-flex; align-items:center; font-size:11px; line-height:1.2; padding:2px 7px; border-radius:999px; border:1px dashed var(--line); background:transparent; color:var(--muted); cursor:pointer; white-space:nowrap; }
  .acct-tag-add:hover { border-color:var(--brand); color:var(--brand); }
  .tag-filter-bar { display:flex; flex-wrap:wrap; gap:6px; align-items:center; margin-bottom:10px; }
  .tag-pill { display:inline-flex; align-items:center; gap:4px; font-size:12px; padding:3px 10px; border-radius:999px; border:1px solid var(--line); background:var(--card); color:var(--ink); cursor:pointer; }
  .tag-pill:hover { border-color:var(--brand); color:var(--brand); }
  .tag-pill.active { background:var(--brand); color:#fff; border-color:var(--brand); }
  .acc-link { text-decoration:none; color:inherit; display:inline-flex; align-items:center; gap:8px; }
  .acc-mini-ava { width:26px; height:26px; border-radius:50%; object-fit:cover; flex:none; border:1px solid rgba(15,23,42,.12); background:#e2e8f0; display:inline-flex; align-items:center; justify-content:center; font-size:11px; font-weight:600; color:#475569; }
  .acc-link:hover .acc-tag { filter:brightness(.95); text-decoration:underline; }
  .nas-file-row { display:flex; align-items:center; justify-content:space-between; gap:10px; padding:8px 12px; border-bottom:1px solid #f1f5f9; }
  .nas-file-row:last-child { border-bottom:none; }
  .nas-file-row:hover { background:#f8fafc; }
  .nas-file-main { display:flex; align-items:center; gap:10px; min-width:0; flex:1; cursor:pointer; }
  .nas-file-name { min-width:0; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; font-size:13.5px; }
  .nas-thumb { width:42px; height:42px; flex:none; }
</style>
</head>
<body>
<div class="shell">
<aside class="sidenav">
  <div class="brand">
    <div class="brand-logo">X</div>
    <div class="brand-name">AutoSocial</div>
  </div>
  <button type="button" class="nav-item" id="nav-overview" onclick="switchTab('overview')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg></span>概览</button>
  <div class="nav-group" id="navGroup-publish">发布</div>
  <button type="button" class="nav-item" id="nav-manual" onclick="switchTab('manual')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h9"/><path d="M16.5 3.5a2.1 2.1 0 0 1 3 3L7 19l-4 1 1-4Z"/></svg></span>新建发帖</button>
  <button type="button" class="nav-item" id="nav-watch" onclick="switchTab('watch')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-3-6.7L21 8"/><path d="M21 3v5h-5"/></svg></span>自动取料</button>
  <button type="button" class="nav-item" id="nav-text" onclick="switchTab('text')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M6 7h4v4c0 3-1.5 5-4 6"/><path d="M14 7h4v4c0 3-1.5 5-4 6"/></svg></span>文案库</button>
  <div class="nav-group" id="navGroup-track">跟踪</div>
  <button type="button" class="nav-item" id="nav-queue" onclick="switchTab('queue')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M9 6h12M9 12h12M9 18h12"/><circle cx="4.5" cy="6" r="1.2"/><circle cx="4.5" cy="12" r="1.2"/><circle cx="4.5" cy="18" r="1.2"/></svg></span>发送队列<span class="nbadge" id="navBadgeQueue" hidden></span></button>
  <button type="button" class="nav-item" id="nav-history" onclick="switchTab('history')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg></span>历史记录</button>
  <button type="button" class="nav-item" id="nav-accounts" onclick="switchTab('accounts')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 3.6-7 8-7s8 3 8 7"/></svg></span>账号实况<span class="nbadge" id="navBadgeAccounts" hidden></span></button>
  <button type="button" class="nav-item" id="nav-analytics" onclick="switchTab('analytics')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 20h18"/><path d="M6 16v-5M11 16V5M16 16v-8"/></svg></span>数据分析</button>
  <div class="nav-group" id="navGroup-ai">AI</div>
  <button type="button" class="nav-item" id="nav-ai" onclick="switchTab('ai')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3l1.8 4.7L18.5 9.5l-4.7 1.8L12 16l-1.8-4.7L5.5 9.5l4.7-1.8z"/></svg></span>AI 工具</button>
  <div class="nav-group" id="navGroup-system">系统</div>
  <button type="button" class="nav-item" id="nav-account-mgr" onclick="switchTab('account-mgr')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="15" r="4"/><path d="m11 12 9-9M17 6l3 3M14.5 8.5l2 2"/></svg></span>账号管理</button>
  <button type="button" class="nav-item" id="nav-archived-accounts" onclick="switchTab('archived-accounts')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3 4h18v4H3zM5 8v12h14V8M9 12h6"/></svg></span>历史账号</button>
  <button type="button" class="nav-item" id="nav-settings" onclick="switchTab('settings')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M4 6h9M17 6h3M4 12h3M11 12h9M4 18h11M19 18h1"/><circle cx="15" cy="6" r="2"/><circle cx="9" cy="12" r="2"/><circle cx="17" cy="18" r="2"/></svg></span>设置</button>
  <button type="button" class="nav-item" id="nav-users" onclick="switchTab('users')"><span class="ico"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="9" cy="8" r="3.5"/><path d="M2.5 20c0-3.5 3-6 6.5-6s6.5 2.5 6.5 6"/><path d="M16 4.6a3.5 3.5 0 0 1 0 6.8M18 14.3c2 .8 3.5 2.9 3.5 5.7"/></svg></span>用户管理</button>
  <div id="navUserBox" style="margin-top:auto;padding:10px;border-top:1px solid var(--line);font-size:12px;color:#cbd5e1;display:flex;align-items:center;justify-content:space-between;gap:6px;" hidden></div>
  <div class="nav-foot"><label class="lang-switch" title="Language / 语言"><svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c2.5 2.7 3.8 5.7 3.8 9s-1.3 6.3-3.8 9c-2.5-2.7-3.8-5.7-3.8-9s1.3-6.3 3.8-9Z"/></svg><select id="langSelect" aria-label="Language" onchange="setUiLang(this.value)">__LANG_OPTIONS__</select></label><div>每 15 秒自动刷新</div></div>
</aside>

<main class="main">
  <header class="topbar">
    <h1 id="pageTitle">概览</h1>
    <span class="clock" id="clock">NAS 时间加载中...</span>
    <span class="spacer"></span>
    <button type="button" class="sec sm" onclick="refreshAll()">刷新</button>
    <span id="topbarRoleBadge" class="badge" hidden></span>
    <button type="button" class="sm" id="topbarNewPostBtn" onclick="switchTab('manual')">+ 新建发帖</button>
  </header>
  <div class="content">

  <!-- ============ 概览 ============ -->
  <section id="tabOverview" class="page">
    <div id="ovAlerts"></div>
    <div class="kpis" id="ovKpis"></div>
    <div class="grid2">
      <div class="card">
        <div class="card-h"><h3>即将发送</h3><span class="sub">按排期时间</span><div class="actions"><button type="button" class="ghost sm" onclick="switchTab('queue')">查看队列 →</button></div></div>
        <div class="list" id="ovUpcoming"><div class="muted">加载中...</div></div>
      </div>
      <div class="card">
        <div class="card-h"><h3>自动取料规则</h3><div class="actions"><button type="button" class="ghost sm" onclick="switchTab('watch')">管理规则 →</button></div></div>
        <div class="list" id="ovRules"><div class="muted">加载中...</div></div>
      </div>
      <div class="card">
        <div class="card-h"><h3>近 7 天发送量</h3></div>
        <div class="bars" id="ovDaily"></div>
      </div>
      <div class="card">
        <div class="card-h"><h3>账号</h3><div class="actions"><button type="button" class="ghost sm" onclick="switchTab('analytics')">数据分析 →</button></div></div>
        <div class="tbl-wrap"><table>
          <thead><tr><th>账号</th><th class="num">今日</th><th class="num">近7天</th><th class="num">待发</th><th class="num">失败</th><th class="num">总浏览</th></tr></thead>
          <tbody id="ovAccounts"></tbody>
        </table></div>
      </div>
    </div>
  </section>

  <!-- ============ 新建发帖 ============ -->
  <section id="tabManual" class="page" hidden>
    <div class="row" role="group" aria-label="发布通道" style="margin-bottom:14px;align-items:center;">
      <button type="button" id="manualModeSocial" aria-pressed="true" onclick="showManualPlatform('social')">𝕏 / 🦋 社媒发帖（X / Bluesky）</button>
      <button type="button" class="sec" id="manualModeTelegram" aria-pressed="false" onclick="showManualPlatform('telegram')">✈ Telegram 选料直发</button>
    </div>
    <div id="manualSocialPanel">
    <div class="card" id="contentWorkspace">
      <div class="card-h">
        <h3>多平台内容工作台</h3>
        <div class="actions">
          <button type="button" class="sec sm" onclick="contentLoad()">刷新内容</button>
          <button type="button" class="sm" onclick="contentEdit(0)">新建内容草稿</button>
        </div>
      </div>
      <p class="muted" id="contentStatus" role="status"></p>
      <form id="contentEditor" onsubmit="contentSave(event)" hidden>
        <div class="fgrid">
          <label class="field"><span class="lbl">草稿标题</span><input id="contentTitle" maxlength="160" required></label>
          <label class="field"><span class="lbl">发布方式</span><select id="contentCategory" onchange="contentRenderTargets()"></select></label>
        </div>
        <label class="field"><span class="lbl">主文案</span><textarea id="contentMain" rows="3" maxlength="30000"></textarea></label>
        <div class="row">
          <button type="button" class="sec sm" onclick="contentPickMedia(-1)">选择 NAS 素材</button>
          <label class="file-btn">上传素材<input type="file" accept="image/*,video/*" onchange="contentUpload(this, -1)"></label>
          <button type="button" class="ghost sm" onclick="contentSetMedia(-1, '')">移除素材</button>
          <span id="contentSharedMedia" class="muted"></span>
          <button type="button" class="ghost sm" onclick="contentPreview(-1)">预览素材</button>
        </div>
        <div class="fgrid" id="contentRepeatFields" hidden>
          <label class="field"><span class="lbl">重发上限（0 为只发一次）</span><input id="contentRepeat" type="number" min="0" max="50" value="0" required></label>
          <label class="field"><span class="lbl">每轮最少间隔天数</span><input id="contentCooldown" type="number" min="1" max="365" value="7" required></label>
        </div>
        <div class="row">
          <label for="contentAccount">添加目标账号</label>
          <select id="contentAccount"></select>
          <button type="button" class="sec sm" onclick="contentAddTarget()">添加账号</button>
        </div>
        <p id="contentTimezone" class="muted"></p>
        <div id="contentTargets"></div>
        <div class="row">
          <button type="submit">保存草稿</button>
          <button type="button" class="sec" id="contentCloseEditor" onclick="document.getElementById('contentEditor').hidden = true">关闭编辑</button>
        </div>
      </form>
      <div id="contentItems"></div>
      <details id="contentCategoryPanel" hidden>
        <summary>内容主题排期</summary>
        <p class="muted">每个发布日按主题取一篇已审核内容。新内容优先，后续循环须等上一轮全部完成并达到冷却期。</p>
        <div id="contentCategories"></div>
        <button type="button" class="sec sm" onclick="contentEditCategory(0)">新建发布主题</button>
        <form id="contentCategoryEditor" onsubmit="contentSaveCategory(event)" hidden>
          <div class="fgrid">
            <label class="field"><span class="lbl">主题名称</span><input id="contentCategoryName" required maxlength="100"></label>
            <label class="field"><span class="lbl">主题发布时间</span><input id="contentCategoryTime" type="time" required></label>
          </div>
          <fieldset><legend>发布日</legend><div id="contentWeekdays" class="row"></div></fieldset>
          <label><input type="checkbox" id="contentCategoryEnabled" checked> 启用主题排期</label>
          <div class="row"><button type="submit">保存主题</button></div>
        </form>
      </details>
    </div>
    <p class="page-desc">单条或批量发帖。选好素材后，每个文件生成一行，可在下方逐条修改文案和时间。</p>
    <div class="card">
      <div class="card-h"><span class="step">1</span><h3>发到哪里</h3></div>
      <div class="fgrid">
        <label class="field"><span class="lbl">目标账号</span><select id="mAccount" onchange="applyBatchAccount()"></select></label>
        <label class="field"><span class="lbl">队列分组</span><select id="mGroup"></select></label>
        <label style="display:none;"><input type="checkbox" id="mWeekly" onchange="updateWeeklyInputMode()"> 由周日历发布</label>
      </div>
    </div>
    <div class="card">
      <div class="card-h"><span class="step">2</span><h3>选择素材</h3><span class="sub">每个文件生成一条帖文</span></div>
      <div class="file-drop">
        <label class="file-btn">📁 从电脑选择<input type="file" id="mLocalFiles" multiple onchange="onLocalFiles(this)"></label>
        <button type="button" class="sec" onclick="openNasModal('manual')">🗄 从 NAS 选择</button>
        <span class="muted" id="mStatus"></span>
      </div>
    </div>
    <div class="card">
      <div class="card-h"><span class="step">3</span><h3>文案</h3><span class="sub">多条文案用单独一行 <code>---</code> 分隔</span>
        <div class="actions">
          <button type="button" class="ghost sm" onclick="switchTab('text')">从文案库选</button>
          <button type="button" class="ghost sm" onclick="saveCurrentText()">存入文案库</button>
        </div>
      </div>
      <textarea id="mText" placeholder="写帖文内容。单条直接写；多条用单独一行 --- 分隔；只发图片/视频可留空。" oninput="updateCharCount(this)"></textarea>
      <div class="counter" id="cntWrap"><span id="cnt">0</span> 字</div>
      <div class="row" style="margin-top:6px;">
        <button type="button" class="sec sm" onclick="fillBySeparator()">按 --- 拆成多条</button>
        <button type="button" class="sec sm" onclick="fillAllRows()">同一文案填入所有行</button>
        <button type="button" class="ghost sm" onclick="clearBatch()">清空全部</button>
      </div>
    </div>
    <div class="card">
      <div class="card-h"><span class="step">4</span><h3>发布时间</h3></div>
      <div class="fgrid">
        <label class="field"><span class="lbl">第一条发布时间</span><input type="datetime-local" id="mStart" onchange="recalcBatchTimes()"></label>
        <div class="field"><span class="lbl">多条之间间隔</span>
          <div class="inline"><input type="number" id="mInterval" value="60" min="1" step="1" style="max-width:100px;" onchange="recalcBatchTimes()"><select id="mIntervalUnit" onchange="recalcBatchTimes()"><option value="minutes">分钟</option><option value="hours">小时</option><option value="days">天</option><option value="weeks">周</option><option value="months">月</option></select></div>
        </div>
        <label class="field"><span class="lbl">随机延迟（分钟）</span><input type="number" id="mJitterMins" value="3" min="0" step="1"><span class="hint">防风控，0 表示准时发</span></label>
        <label style="display:none;">发后保留(小时, 0=不删)：<input type="number" id="mDelHrs" value="0" min="0" step="1"></label>
        <label style="display:none;">删帖防风控延迟(分钟, 0=不延迟)：<input type="number" id="mDelJitterMins" value="30" min="0" step="1"></label>
      </div>
    </div>
    <div class="card" id="batchCard">
      <div class="card-h"><h3>待提交列表</h3><span class="sub" id="batchSummary">还没有内容。选择素材或按 --- 拆分文案后会出现在这里。</span></div>
      <div class="tbl-wrap" id="batchWrap" hidden><table id="batchTable" style="display:none;">
        <thead><tr><th style="width:130px;">账号</th><th style="width:200px;">媒体文件</th><th>推文文字</th><th style="width:200px;">排期时间</th><th style="width:60px;"></th></tr></thead>
        <tbody id="batchBody"></tbody>
      </table></div>
    </div>
    <div class="submit-bar">
      <span class="summary" id="submitSummary">填写文案或选择素材后提交</span>
      <span class="spacer"></span>
      <button type="button" class="lg" id="mSubmitBtn" onclick="submitUnified()">加入排期队列</button>
    </div>
    </div>
    <div id="manualTgPanel" hidden>
      <p class="page-desc">从 NAS 直接挑图片/视频发到 Telegram 群组、频道或私聊。发到 Telegram 不会把素材算作 X 已用；同一个目标默认不重复发。</p>
<div class="card">
      <div class="card-h"><h3>选择素材</h3><div class="actions"><span class="muted">发到</span><select id="tgChat" onchange="tgLoadDir(tgCur)"></select></div></div>
      <div class="tg-bar">
        <button type="button" class="sec sm" onclick="tgLoadDir(tgParent)" id="tgUpBtn">← 上一级</button>
        <code id="tgPath">/</code>
        <span style="flex:1"></span>
        <label class="inline"><input type="checkbox" id="tgHideSent" onchange="tgRender()"> 隐藏已发过的</label>
        <button type="button" class="sec sm" onclick="tgSelectPage(true)">全选本页文件</button>
        <button type="button" class="sec sm" onclick="tgSelectPage(false)">取消本页</button>
      </div>
      <div id="tgList" class="tg-grid"><div class="muted">加载中…</div></div>
      <div class="muted" style="margin-top:8px;">点文件夹进入；勾选文件夹左上角的方框 = 发送整个文件夹。绿色「已发」表示之前已发到当前目标。</div>
    </div>

    <div class="card">
      <div class="card-h"><h3>发送</h3><div class="actions"><button type="button" class="sec sm" onclick="tgClearSel()">清空已选</button></div></div>
      <div id="tgSelSummary" class="muted" style="margin-bottom:10px;">还没有选择素材</div>
      <div class="fgrid">
        <label class="field wide"><span class="lbl">文案（可留空，最多 1024 字）</span><textarea id="tgCaption" placeholder="会附在第一条消息上；勾选下面的选项可每条/每组都带"></textarea></label>
        <div class="field wide">
          <div class="inline" style="gap:18px;">
            <label class="inline"><input type="checkbox" id="tgAlbum" checked> 合并为相册（每组最多 10 个）</label>
            <label class="inline"><input type="checkbox" id="tgCaptionEach"> 每条/每组都带文案</label>
            <label class="inline"><input type="checkbox" id="tgSkipSent" checked> 跳过已发到该目标的</label>
            <label class="inline"><input type="checkbox" id="tgRecursive" checked> 文件夹包含子文件夹</label>
            <label class="inline" title="Telegram 机器人单个文件上限 50MB，超过的视频用 ffmpeg 压缩到 720p 左右再发"><input type="checkbox" id="tgCompress" checked> 超过 50MB 的视频自动压缩</label>
          </div>
        </div>
      </div>
      <div class="inline" style="margin-top:12px;"><button type="button" id="tgSendBtn" onclick="tgSend()">发送到 Telegram</button></div>
      <div id="tgJobBox" style="margin-top:12px;"></div>
    </div>

<div class="card">
      <div class="card-h"><h3>最近发送</h3><div class="actions"><button type="button" class="sec sm" onclick="tgLoadHistory()">刷新</button></div></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>时间</th><th>目标</th><th>文件</th><th class="num">大小</th><th>备注</th><th>操作</th></tr></thead>
        <tbody id="tgHistBody"></tbody>
      </table></div>
    </div>
    </div>
  </section>

  <!-- ============ 自动取料 ============ -->
  <section id="tabWatch" class="page" hidden>
    <p class="page-desc">监听 NAS 文件夹，按计划自动取一个新文件发出。自动递归子文件夹，SHA-256 指纹保证不重复，超过 2:20 的视频自动跳过。</p>
    <div class="card">
      <div class="card-h"><h3>运行中的规则</h3><div class="actions"><button type="button" class="sm" onclick="cancelEditWatch();document.getElementById('watchFormCard').scrollIntoView({behavior:'smooth'})">+ 新建规则</button></div></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>账号</th><th>监听文件夹</th><th>计划 / 下次执行</th><th>指纹</th><th>状态与最近记录</th><th>操作</th></tr></thead>
        <tbody id="watchTableBody"></tbody>
      </table></div>
    </div>
    <form class="card" id="watchFormCard" onsubmit="createWatchRule(event)">
      <div class="card-h"><h3 id="watchFormTitle">新建自动取料规则</h3></div>
      <div class="fgrid">
        <label class="field"><span class="lbl">账号</span><select id="watchAccount" required></select></label>
        <label class="field"><span class="lbl">放入队列分组</span><select id="watchGroup"></select></label>
        <div class="field wide"><span class="lbl">NAS 文件夹</span>
          <div class="inline"><input type="text" id="watchFolder" placeholder="点击右侧按钮选择" readonly required><button type="button" class="sec" onclick="openNasModal('folder')">选择文件夹</button></div>
        </div>
        <label class="field"><span class="lbl">首次执行时间</span><input type="datetime-local" id="watchNextRun" required></label>
        <label class="field"><span class="lbl">排期方式</span>
          <select id="watchMode" onchange="toggleWatchMode()">
            <option value="interval">按间隔 + 每日活跃时段</option>
            <option value="slots">每日固定时间点</option>
          </select>
        </label>
      </div>
      <div class="fgrid" style="margin-top:12px;">
        <span id="watchIntervalBox" style="display:contents;">
          <div class="field"><span class="lbl">间隔</span>
            <div class="inline"><input type="number" id="watchInterval" value="60" min="1" step="1" style="max-width:100px;"><select id="watchIntervalUnit"><option value="minutes">分钟</option><option value="hours">小时</option><option value="days">天</option><option value="weeks">周</option><option value="months">月</option></select></div>
          </div>
          <div class="field"><span class="lbl">活跃时段</span><span id="watchActiveInfo" class="active-info">—</span><span class="hint">跟随账号设置，在「<a href="javascript:void(0)" onclick="switchTab('account-mgr')">账号管理</a>」统一修改</span></div>
        </span>
        <span id="watchSlotsBox" style="display:none;">
          <label class="field"><span class="lbl">每日时间点</span><input type="text" id="watchSlots" placeholder="09:00, 14:00, 20:30"><span class="hint">用逗号分隔</span></label>
        </span>
        <label class="field"><span class="lbl">随机延迟（分钟）</span><input type="number" id="watchJitterMins" value="3" min="0" step="1"><span class="hint">0 表示准时发</span></label>
        <label style="display:none;">发后保留(小时, 0=不删)：<input type="number" id="watchDelHrs" value="0" min="0" step="1"></label>
        <label style="display:none;">删帖防风控延迟(分钟, 0=不延迟)：<input type="number" id="watchDelJitterMins" value="30" min="0" step="1"></label>
      </div>
      <div class="fgrid" style="margin-top:12px;">
        <label class="field"><span class="lbl">文案来源</span><select id="watchCaptionCategory" onchange="updateWatchCaptionSource()"><option value="">使用下方文案池</option></select></label>
        <label class="field wide"><span class="lbl">文案池</span><textarea id="watchCaption" placeholder="可留空。多条文案用单独一行 --- 分隔，每次随机抽一条；支持换行和 {name}"></textarea></label>
      </div>
      <div class="row" style="justify-content:flex-end;">
        <button type="button" id="watchCancelBtn" class="sec" style="display:none;" onclick="cancelEditWatch()">取消编辑</button>
        <button type="submit" id="watchSubmitBtn">添加自动取料规则</button>
      </div>
    </form>
<div class="card" id="tgRulesCard">
      <div class="card-h"><h3>Telegram 自动取料</h3><div class="actions"><button type="button" class="sm" onclick="tgEditRule(null)">+ 新建规则</button></div></div>
      <p class="muted" style="margin:0 0 10px;">和发推的自动取料一样：监听一个 NAS 文件夹，按计划每次取没发过的新文件发到指定目标。每个目标单独记录已发，不会重复；和 X 的已用记录互不影响。</p>
      <div class="tbl-wrap"><table>
        <thead><tr><th>规则 / 目标</th><th>监听文件夹</th><th>计划 / 下次执行</th><th>剩余素材</th><th>最近记录</th><th>操作</th></tr></thead>
        <tbody id="tgRulesBody"></tbody>
      </table></div>
      <div id="tgRuleForm" hidden style="margin-top:14px;border-top:1px solid var(--line2);padding-top:14px;">
        <h3 id="tgRuleFormTitle" style="margin:0 0 10px;font-size:15px;">新建 Telegram 自动取料规则</h3>
        <div class="fgrid">
          <label class="field"><span class="lbl">规则名称</span><input type="text" id="trName" placeholder="可留空，如 每日推广图"></label>
          <label class="field"><span class="lbl">发到</span><select id="trChat"></select></label>
          <div class="field wide"><span class="lbl">NAS 文件夹</span>
            <div class="inline"><input type="text" id="trFolder" placeholder="点击右侧按钮选择" readonly><button type="button" class="sec" onclick="tgPickFolder()">选择文件夹</button>
            <label class="inline"><input type="checkbox" id="trRecursive" checked> 包含子文件夹</label></div>
          </div>
          <label class="field"><span class="lbl">每次发几个</span><input type="number" id="trPerRun" value="1" min="1" max="10" step="1"><span class="hint">多于 1 个时可合并成相册</span></label>
          <label class="field"><span class="lbl">取料顺序</span><select id="trOrder"><option value="random">随机</option><option value="name">按文件名顺序</option><option value="newest">最新的先发</option><option value="oldest">最早的先发</option></select></label>
          <label class="field"><span class="lbl">首次执行时间</span><input type="datetime-local" id="trNextRun"><span class="hint">留空 = 1 分钟后开始</span></label>
          <label class="field"><span class="lbl">排期方式</span><select id="trMode" onchange="tgRuleModeUi()"><option value="interval">按间隔 + 每日活跃时段</option><option value="slots">每日固定时间点</option></select></label>
        </div>
        <div class="fgrid" style="margin-top:12px;">
          <span id="trIntervalBox" style="display:contents;">
            <div class="field"><span class="lbl">间隔</span><div class="inline"><input type="number" id="trInterval" value="60" min="1" step="1" style="max-width:100px;"><select id="trUnit"><option value="minutes">分钟</option><option value="hours">小时</option><option value="days">天</option><option value="weeks">周</option><option value="months">月</option></select></div></div>
            <div class="field"><span class="lbl">活跃时段</span><span id="trActiveInfo" class="active-info">—</span><span class="hint">跟随这个发送目标的设置，在「<a href="javascript:void(0)" onclick="switchTab('account-mgr')">账号管理</a>」统一修改</span></div>
          </span>
          <span id="trSlotsBox" style="display:none;"><label class="field"><span class="lbl">每日时间点</span><input type="text" id="trSlots" placeholder="09:00, 14:00, 20:30"><span class="hint">用逗号分隔</span></label></span>
          <label class="field"><span class="lbl">随机延迟（分钟）</span><input type="number" id="trJitter" value="3" min="0" step="1"><span class="hint">0 表示准时发</span></label>
        </div>
        <div class="fgrid" style="margin-top:12px;">
          <label class="field wide"><span class="lbl">文案池</span><textarea id="trCaption" placeholder="可留空。多条文案用单独一行 --- 分隔，每次随机抽一条；支持 {name}（文件名）"></textarea></label>
          <div class="field wide"><div class="inline" style="gap:18px;">
            <label class="inline"><input type="checkbox" id="trAlbum" checked> 合并为相册</label>
            <label class="inline"><input type="checkbox" id="trCompress" checked> 超过 50MB 的视频自动压缩</label>
            <label class="inline"><input type="checkbox" id="trEnabled" checked> 启用</label>
          </div></div>
        </div>
        <div class="row" style="justify-content:flex-end;gap:8px;display:flex;margin-top:10px;">
          <button type="button" class="sec" onclick="tgCloseRuleForm()">取消</button>
          <button type="button" id="trSubmit" onclick="tgSaveRule()">保存规则</button>
        </div>
      </div>
    </div>
  </section>

  <!-- ============ 文案库 ============ -->
  <section id="tabText" class="page" hidden>
    <details class="card">
      <summary>新增文案 <span class="sub">手动保存一条文案</span></summary>
      <form onsubmit="addTextAsset(event)">
        <textarea name="content" placeholder="输入要保存的文案" aria-label="文案" required></textarea>
        <div class="row" style="justify-content:flex-end;">
          <label class="inline">文案分类 <select name="category" id="textSaveCategory"><option value="">未分类</option></select></label>
          <button type="submit">保存文案</button>
        </div>
      </form>
    </details>
    
    <div class="card">
      <div class="card-h"><h3>文案列表</h3><span class="sub">相同文案的历史推文归为同一素材，指标为累计值</span>
        <div class="actions">
          <button type="button" class="sec sm" onclick="importTextPosts(this)">同步历史帖文</button>
        </div>
      </div>
      <div class="filters">
        <input id="textSearch" class="grow" type="search" placeholder="搜索文案关键词" aria-label="搜索文案关键词" oninput="renderTextAssets()">
        <select id="textAccount" onchange="loadTextAssets()" title="统计账号"><option value="">全部账号</option></select>
        <select id="textFilterCategory" onchange="loadTextAssets()" title="文案分类"><option>全部分类</option></select>
        <select id="textSort" onchange="renderTextAssets()" title="排序"><option value="new">最新添加在前</option><option value="views">浏览最高在前</option></select>
        <select id="textPublishedFilter" onchange="renderTextAssets()" title="发布状态">
          <option value="">全部状态</option><option value="published">已发布</option><option value="unpublished">未发布</option>
        </select>
        <span class="btn-group">
          <button type="button" class="ghost sm" onclick="addTextCategory()">+ 新建文案分类</button>
          <button type="button" id="renameTextCategory" class="ghost sm" onclick="renameSelectedTextCategory()" disabled>重命名</button>
          <button type="button" id="deleteTextCategory" class="del" onclick="deleteSelectedTextCategory()" disabled>删除</button>
        </span>
      </div>
      <div class="batchbar" id="textBatchBar">
        <span><b id="textSelCount">0</b> 条已选</span>
        <button type="button" class="ghost sm" onclick="selectAllFilteredText()">全选筛选结果</button>
        <button type="button" class="ghost sm" onclick="clearTextSel()">清空</button>
        <span class="sep"></span>
        <label class="inline">改分类为 <select id="textBatchCategory"></select></label>
        <button type="button" class="sec sm" onclick="batchSetTextCategory()">应用</button>
        <button type="button" class="del" onclick="batchDeleteText()">批量删除</button>
        <span class="sep"></span>
        <button type="button" class="sm" onclick="toggleReplacePanel()">查找替换</button>
      </div>
      <div class="replace-panel" id="textReplacePanel" hidden>
        <div class="row" style="gap:8px;align-items:flex-end;">
          <label class="field grow"><span class="lbl">查找</span><input type="text" id="rpFind" placeholder="要找的文字，例如 example.com" oninput="previewReplace()"></label>
          <label class="field grow"><span class="lbl">替换为（留空 = 删除这段文字）</span><input type="text" id="rpWith" placeholder="新的文字，例如 gv1069.site" oninput="previewReplace()"></label>
        </div>
        <div class="row" style="gap:14px;margin-top:8px;">
          <label class="inline"><input type="radio" name="rpScope" value="sel" onchange="previewReplace()"> 只改已选的</label>
          <label class="inline"><input type="radio" name="rpScope" value="filtered" checked onchange="previewReplace()"> 改当前筛选结果全部</label>
          <label class="inline"><input type="checkbox" id="rpCase" onchange="previewReplace()"> 区分大小写</label>
          <label class="inline" title="高级：用正则表达式查找，替换里可用 $1 引用分组"><input type="checkbox" id="rpRegex" onchange="previewReplace()"> 正则</label>
          <span class="grow"></span>
          <button type="button" id="rpApply" onclick="applyReplace()" disabled>替换</button>
        </div>
        <div id="rpPreview" class="rp-preview"></div>
      </div>
      <div id="aiDrafts"></div>
      <p id="textAssetStatus" class="muted" role="status"></p>
      <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th style="width:28px;"><input type="checkbox" id="textSelPage" title="选中本页" onchange="toggleTextPage(this.checked)"></th><th>文案</th><th>文案分类</th><th class="num">已发/同步</th><th class="num">浏览</th><th class="num">赞</th><th class="num">转</th><th class="num">评</th><th class="num">藏</th><th>上次发布</th><th>操作</th></tr></thead>
        <tbody id="textAssetRows"></tbody>
      </table></div>
      <div class="pager" id="textPager"></div>
    </div>
  </section>

  <!-- ============ 发送队列 ============ -->
  <section id="tabQueue" class="page" hidden>
    <div class="card qfilter-card">
      <div class="card-h"><h3>筛选</h3><span class="sub">同时作用于下方的发布日历和队列列表</span></div>
      <div class="side-tabs" id="queueGroupTabs"></div>
      <div class="filters" style="margin-bottom:0;">
        <input type="text" id="qFilterKw" class="grow" oninput="renderPostsTable();renderCalendar()" placeholder="搜索文案 / 文件名 / 指纹 / 报错">
        <select id="qFilterAcc" onchange="renderPostsTable();renderCalendar()"><option value="">全部账号</option></select>
        <select id="qFilterStatus" onchange="renderPostsTable();renderCalendar()">
          <option value="open" selected>未发送（待发 / 失败）</option>
          <option value="">全部状态</option>
          <option value="pending">待发</option>
          <option value="weekly">等待周排期</option>
          <option value="running">发送中</option>
          <option value="sent">已发</option>
          <option value="deleted_on_x">已从 X 删除</option>
          <option value="failed">失败</option>
        </select>
        <select id="qFilterSort" onchange="renderPostsTable();renderCalendar()">
          <option value="sched_asc" selected>最近要发的在前</option>
          <option value="sched_desc">排期从新到旧</option>
          <option value="id_desc">最新创建在前</option>
        </select>
        <details>
          <summary>更多筛选</summary>
          <div class="more" style="position:absolute;z-index:5;min-width:420px;right:0;box-shadow:0 8px 24px rgba(16,24,40,.12);background:#fff;">
            <select id="qFilterMedia" onchange="renderPostsTable();renderCalendar()">
              <option value="">全部媒体类型</option>
              <option value="video">仅视频</option>
              <option value="image">仅图片</option>
              <option value="media">含图片或视频</option>
              <option value="text">纯文字</option>
            </select>
            <select id="qFilterDelPlan" onchange="renderPostsTable();renderCalendar()">
              <option value="">全部删帖设置</option>
              <option value="auto_del">已设自动从X删</option>
              <option value="keep">不自动删</option>
            </select>
            <span class="inline"><input type="date" id="qFilterFrom" onchange="renderPostsTable();renderCalendar()" title="排期起始日期"> ~ <input type="date" id="qFilterTo" onchange="renderPostsTable();renderCalendar()" title="排期截止日期"></span>
          </div>
        </details>
        <button type="button" class="ghost sm" onclick="resetQueueFilters()">重置</button>
        <label class="inline" title="在 7 天排期里显示自动取料的预计时间"><input type="checkbox" id="qShowRules" checked onchange="renderCalendar()"> 显示预计取料</label>
        <span id="qFilterCount" class="count"></span>
      </div>
    </div>
    <div class="card">
      <div class="card-h"><h3>发布日历</h3><span class="sub" id="calSub"></span>
        <div class="actions"><span class="seg" role="group" aria-label="日历视图"><button type="button" id="calWeek" class="on" onclick="setCalView('week')">周</button><button type="button" id="calMonth" onclick="setCalView('month')">月</button></span>
        <span class="cal" style="display:inline-flex;gap:8px;" id="calLegend"><span class="chip post">08:00</span> 已排期的推文 <span class="chip ai">08:00</span> AI 排期 <span class="chip rule">08:00</span> 预计自动取料</span></div></div>
      <div class="cal" id="calGrid"><div class="muted">加载中…</div></div>
    </div>
    <div class="card">
      <div class="card-h"><h3>发送队列</h3><span id="qQuickStats" class="sub"></span>
        <div class="actions">
          <button type="button" class="ghost sm" onclick="addQueueGroup()">+ 新建队列分组</button>
          <button type="button" class="ghost sm" onclick="openBatchResched()">批量改期</button>
          <button type="button" class="ghost sm" id="qPauseBtn" onclick="toggleQueuePause()" hidden>暂停该账号队列</button>
          <button type="button" class="ghost sm" onclick="clearSentNow()">清理已发记录</button>
          <button type="button" class="sec sm" onclick="loadPosts()">刷新</button>
        </div>
      </div>
      <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th style="width:130px;">排期时间</th><th style="width:130px;">分组 / 账号</th><th style="width:210px;">素材</th><th>内容</th><th style="width:80px;">状态</th><th style="width:210px;">操作</th></tr></thead>
        <tbody id="tbody"></tbody>
      </table></div>
      <div class="pager" id="queuePager"></div>
    </div>
  </section>

  <!-- ============ 历史记录 ============ -->
  <section id="tabHistory" class="page" hidden>
    <div class="card">
      <div class="card-h"><h3>历史发送记录</h3>
        <div class="actions">
          <label class="inline"><input type="checkbox" id="histIncFailed" onchange="loadHistory()"> 包含失败</label>
          <button type="button" class="sec sm" onclick="loadHistory()">刷新</button>
        </div>
      </div>
      <div class="filters">
        <input type="text" id="histFilterKw" class="grow" oninput="renderHistoryTable()" placeholder="搜索文案 / 文件名 / 指纹 / Buffer ID">
        <select id="histFilterAcc" onchange="loadHistory()"><option value="">全部账号</option></select>
        <select id="histFilterGroup" onchange="renderHistoryTable()"><option value="">全部分组</option></select>
        <select id="histFilterMedia" onchange="renderHistoryTable()">
          <option value="">全部媒体</option>
          <option value="video">仅视频</option>
          <option value="image">仅图片</option>
          <option value="text">纯文字</option>
        </select>
        <span class="inline"><input type="date" id="histFilterFrom" onchange="renderHistoryTable()"> ~ <input type="date" id="histFilterTo" onchange="renderHistoryTable()"></span>
        <span id="histCount" class="count"></span>
      </div>
      <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th style="width:130px;">发送时间</th><th style="width:130px;">分组 / 账号</th><th style="width:210px;">素材</th><th>推文内容</th><th class="num">赞 / 转 / 评</th><th>状态</th><th></th></tr></thead>
        <tbody id="histTableBody"></tbody>
      </table></div>
      <div class="pager" id="histPager"></div>
    </div>
  </section>

  <!-- ============ 账号实况 ============ -->
  <section id="tabAccounts" class="page" hidden>
    <div class="card">
      <div class="card-h"><h3>账号实况</h3><span class="sub" id="accLiveSub"></span>
        <div class="actions"><button type="button" class="sec sm" onclick="loadAccountsLive(true)">刷新 Buffer 状态</button></div></div>
      <div id="accLiveSummary" class="row" style="gap:8px;margin-bottom:4px;"></div>
      <div id="accLiveTagFilterBar" class="tag-filter-bar" hidden></div>
    </div>
    <div id="accLiveGrid" class="acc-grid"></div>
  </section>

  <!-- ============ 数据分析 ============ -->
  <section id="tabAnalytics" class="page" hidden>
    <div class="card">
      <div class="card-h"><h3>发送汇总</h3><div class="actions"><button type="button" class="sec sm" onclick="loadSummary()">刷新</button></div></div>
      <div id="sumBadges" class="kpis" style="margin-bottom:14px;"></div>
      <div class="tbl-wrap" style="margin-bottom:14px;"><table>
        <thead><tr><th>账号</th><th class="num">今日</th><th class="num">近7天</th><th class="num">累计</th><th class="num">待发</th><th class="num">失败</th><th class="num hide-sm">已从X删</th><th class="num hide-sm">已用指纹</th><th class="num hide-sm">超长跳过</th><th class="num">总浏览</th><th class="num">总点赞</th></tr></thead>
        <tbody id="sumAccBody"></tbody>
      </table></div>
      <div class="bars" id="sumDaily"></div>
    </div>
    <div class="card">
      <div class="card-h"><h3>最佳发帖时间</h3><span class="sub" id="hmSub"></span>
        <div class="actions">
          <select id="hmAccount" onchange="loadHeatmap()"><option value="">全部账号</option></select>
          <select id="hmMetric" onchange="renderHeatmap()"><option value="views">平均浏览</option><option value="er">平均互动率</option><option value="n">发帖数</option></select>
          <select id="hmDays" onchange="loadHeatmap()"><option value="30">近 30 天</option><option value="90" selected>近 90 天</option><option value="3650">全部</option></select>
        </div></div>
      <div id="hmTop" style="margin-bottom:10px;font-size:13px;"></div>
      <div class="tbl-wrap"><table class="heat" id="hmTable"></table></div>
      <div class="muted" style="font-size:12px;margin-top:6px;">按推文发出的时间（服务器时区）统计。颜色越深效果越好，格子里的小数字是样本条数，样本少于 3 条的格子仅供参考。</div>
    </div>
    
    <div class="card">
      <div class="card-h"><h3>素材表现排行</h3>
        <div class="actions">
          <span id="syncAnaStatus" class="muted" role="status"></span>
          <button type="button" id="syncAnaBtn" class="sm" onclick="syncAnalytics()">同步所有账号数据</button>
        </div>
      </div>
      <div class="filters">
        <select id="anaAccount" onchange="loadAnalytics()"><option value="">全部账号</option></select>
        <select id="anaSort" onchange="loadAnalytics()">
          <option value="score">按综合热度排序</option>
          <option value="sent_desc">按发布时间（最新在前）</option>
          <option value="sent_asc">按发布时间（最早在前）</option>
          <option value="views">按浏览量</option>
          <option value="likes">按点赞</option>
          <option value="reposts">按转发</option>
          <option value="replies">按回复</option>
        </select>
        <div id="anaSummary" class="inline" style="margin-left:auto;"></div>
      </div>
      <div class="tbl-wrap"><table class="tbl">
        <thead><tr><th class="num">#</th><th>账号</th><th>预览</th><th>素材与指纹</th><th>推文摘要</th><th class="num">浏览</th><th class="num">赞</th><th class="num">转</th><th class="num">评</th><th class="num">藏</th><th class="num">互动率</th><th>操作</th></tr></thead>
        <tbody id="anaTableBody"></tbody>
      </table></div>
      <div class="pager" id="anaPager"></div>
    </div>
  </section>

  <!-- ============ 设置 ============ -->
  

  <!-- ============ 账号管理 ============ -->
  <section id="tabAccountMgr" class="page" hidden>
    <div class="card">
      <div class="card-h"><h3>添加账号</h3></div>
      <div class="row" role="group" aria-label="账号连接方式" style="margin-bottom:14px;">
        <button type="button" id="accountModeBuffer" aria-pressed="true" aria-controls="accountBufferPanel" onclick="showAccountConnection('buffer')">通过 Buffer</button>
        <button type="button" class="sec" id="accountModeDirect" aria-pressed="false" aria-controls="accountDirectPanel" onclick="showAccountConnection('direct')">平台直连</button>
      </div>

      <div id="accountBufferPanel" role="region" aria-labelledby="accountModeBuffer">
        <p class="muted">连接 Buffer 后，导入其中已连接的 X、Instagram、Facebook Pages、Threads、LinkedIn 和 TikTok 频道。</p>
        <form class="row" style="margin-bottom:18px;align-items:flex-end;" onsubmit="addBufferAccount(event)">
          <label class="field"><span class="lbl">连接名称（可选）</span><input type="text" id="bufNewLabel" maxlength="40" placeholder="如团队排期"></label>
          <label class="field" style="flex:1;min-width:240px;"><span class="lbl">Buffer API Key</span><input type="password" id="bufNewKey" autocomplete="new-password" required></label>
          <button type="submit" id="bufNewBtn">连接并导入频道</button>
        </form>
        <div class="fgrid">
          <label class="field"><span class="lbl">更换主账号 API Key <span id="bufKeyStatus" class="muted"></span></span>
            <input type="password" id="bufApiKey" placeholder="留空表示不修改" autocomplete="new-password"></label>
          <label class="field"><span class="lbl">公网媒体域名</span>
            <input type="text" id="bufMediaBase" placeholder="https://media.example.com"><span class="hint">供 Buffer 读取图片和视频的 HTTPS 媒体中转地址</span></label>
        </div>
        <div class="row">
          <button type="button" onclick="saveBufferConfig()">保存设置</button>
          <button type="button" class="sec" onclick="syncBufferChannels()">同步 Buffer 频道</button>
          <span id="bufSyncMsg" class="muted"></span>
        </div>
        <div style="margin-top:18px;">
          <div class="lbl" style="font-size:13px;font-weight:550;color:var(--text2);margin-bottom:6px;">Buffer 账号与频道</div>
          <div class="tbl-wrap"><table>
            <thead><tr><th>Buffer 账号</th><th>API Key</th><th>已绑定频道</th><th></th></tr></thead>
            <tbody id="bufAccountRows"></tbody>
          </table></div>
          <div id="bufChannelList" class="muted" hidden></div>
        </div>
      </div>

      <div id="accountDirectPanel" role="region" aria-labelledby="accountModeDirect" hidden>
        <label class="field" style="max-width:240px;">
          <span class="lbl">选择平台</span>
          <select id="directAccountPlatform" onchange="showDirectAccountPlatform()">
            <option value="bluesky">Bluesky</option>
            <option value="telegram">Telegram</option>
          </select>
        </label>
        <form id="directBluesky" class="row" onsubmit="addBskyAccount(event)" style="gap:10px;align-items:flex-end;">
          <label class="field"><span class="lbl">账号别名（英文/数字）</span><input id="bskyName" type="text" placeholder="如 bsky_main" style="width:150px;"></label>
          <label class="field"><span class="lbl">Bluesky Handle</span><input id="bskyHandle" type="text" required placeholder="yourname.bsky.social" style="width:210px;"></label>
          <label class="field"><span class="lbl">App Password（应用密码）</span><input id="bskyPass" type="password" autocomplete="new-password" required placeholder="xxxx-xxxx-xxxx-xxxx" style="width:200px;"></label>
          <label class="field"><span class="lbl">PDS 地址</span><input id="bskyPds" type="text" value="https://bsky.social" style="width:150px;"></label>
          <label class="field"><span class="lbl">默认内容标签</span><select id="bskyLabel" style="width:150px;">
            <option value="sexual">sexual (擦边/性暗示)</option>
            <option value="porn">porn (露骨成人)</option>
            <option value="nudity">nudity (裸露)</option>
            <option value="">无标签</option>
          </select></label>
          <button type="submit" id="bskyAddBtn">连接 Bluesky</button>
          <span id="bskyMsg" class="muted" role="status"></span>
        </form>
        <div id="directTelegram" hidden style="margin-top:12px;">
<div class="card" id="tgSetupCard">
      <div class="card-h"><h3>机器人与发送目标</h3><div class="actions"><span id="tgBotStatus"></span></div></div>
      <div class="fgrid">
        <div class="field wide"><span class="lbl">Bot Token</span>
          <div class="inline"><input type="password" id="tgToken" placeholder="在 Telegram 找 @BotFather → /newbot，复制它给的 Token 粘贴到这里" autocomplete="off" style="flex:1;min-width:260px;"><button type="button" class="sec" onclick="tgSaveToken()">保存并验证</button></div>
          <span class="hint">Token 只保存在 NAS 的数据库里。把机器人拉进群（频道要设为管理员），在群里随便发一句话，再点下面的「查找」。</span>
        </div>
      </div>
      <div class="tg-bar" style="margin-top:14px;"><b>发送目标</b><span class="spacer" style="flex:1"></span><button type="button" class="sec sm" onclick="tgDiscover()">查找机器人所在的群/频道</button></div>
      <div id="tgDiscoverBox"></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>名称</th><th>Chat ID</th><th>操作</th></tr></thead>
        <tbody id="tgChatsBody"></tbody>
      </table></div>
      <div class="inline" style="margin-top:10px;"><input type="text" id="tgNewName" placeholder="名称，如 素材群" style="width:160px;"><input type="text" id="tgNewId" placeholder="Chat ID，如 -100123… 或 @频道名" style="width:240px;"><button type="button" class="sec sm" onclick="tgAddChat()">手动添加</button></div>
    </div>
        </div>
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>发布账号</h3></div>
      <div id="accTagFilterBar" class="tag-filter-bar" hidden></div>
      <div class="tbl-wrap"><table>
        <thead><tr><th>账号</th><th>标签</th><th>连接方式</th><th>活跃时段</th><th class="num">待发</th><th class="num">已发</th><th>更新时间</th><th></th></tr></thead>
        <tbody id="accTableBody"></tbody>
      </table></div>
    </div>

    <div class="card">
      <div class="card-h"><h3>连接数据源</h3><span class="sub">读取 X 和 Threads 的官方帖文指标，可与 Buffer 发布同时使用。</span></div>
      <form id="analysisSourceForm" class="row" style="align-items:flex-end;" onsubmit="saveAnalysisSource(event)">
        <label class="field"><span class="lbl">发布账号</span><select id="analysisSourceAccount" required onchange="renderAnalysisSource()"></select></label>
        <label class="field"><span class="lbl">平台访问令牌</span><input id="analysisSourceToken" type="password" maxlength="4096" autocomplete="new-password" required></label>
        <button type="submit" id="analysisSourceSave">保存授权</button>
        <button type="button" id="analysisSourceRemove" class="sec" onclick="removeAnalysisSource()" hidden>断开授权</button>
        <span id="analysisSourceStatus" class="muted" role="status"></span>
      </form>
    </div>

  </section>

  <section id="tabArchivedAccounts" class="page" hidden>
    <p class="page-desc">保留历史的账号不会参与发布与自动取料。彻底删除会清除该账号的帖子、分析与关联素材记录。</p>
    <div class="card">
      <div class="card-h"><h3>历史账号</h3><div class="actions"><button type="button" class="sec sm" onclick="loadArchivedAccounts()">刷新</button></div></div>
      <div class="tbl-wrap"><table><thead><tr><th>账号</th><th>平台</th><th>移除时间</th><th class="num">帖子</th><th class="num">分析记录</th><th></th></tr></thead>
        <tbody id="archivedAccountBody"></tbody></table></div>
    </div>
  </section>

  <section id="tabAiMenu" class="page" hidden>
    <div class="card" id="aiPlanCard">
      <div class="card-h"><h3>✨ AI 智能排期</h3><span class="sub">AI 分析这个账号表现最好的素材和时段，生成一份新排期，你确认后才加入队列</span></div>
      <div class="row" style="gap:10px;align-items:flex-end;">
        <label class="field"><span class="lbl">账号</span><select id="apAccount"></select></label>
        <label class="field"><span class="lbl">排未来几天</span><select id="apDays"><option>1</option><option>2</option><option selected>3</option><option>5</option><option>7</option></select></label>
        <label class="field"><span class="lbl">每天几条</span><input type="number" id="apPerDay" value="4" min="1" max="20" style="width:80px;"></label>
        <label class="field"><span class="lbl">文案从哪个分类选</span><select id="apCategory"></select></label>
        <label class="field" title="这个账号最近这么多天发过的素材不会再选"><span class="lbl">素材冷却（天）</span><input type="number" id="apMediaCool" value="14" min="0" max="365" style="width:80px;"></label>
        <button type="button" id="apBtn" onclick="runAiPlan()">AI 分析并生成排期</button>
      </div>
      <p id="apStatus" class="muted" style="margin:8px 0 0;"></p>
      <div id="apResult" hidden>
        <div id="apSummary" class="ap-summary"></div>
        <div class="tbl-wrap"><table class="tbl"><thead><tr><th style="width:28px;"><input type="checkbox" id="apAll" checked onchange="apToggleAll(this.checked)"></th><th style="width:190px;">发送时间</th><th>素材</th><th>文案（可修改）</th><th>AI 理由</th></tr></thead><tbody id="apRows"></tbody></table></div>
        <div class="row" style="margin-top:10px;gap:10px;align-items:center;">
          <label class="inline">放入队列分组 <select id="apGroup"></select></label>
          <label class="inline" title="勾选后，这些 AI 排期发完之前，这个账号的自动取料会暂停；发完后自动恢复"><input type="checkbox" id="apTakeover" checked> AI 接管（排期期间暂停自动取料）</label>
          <label class="inline" title="每条在设定时间后随机延迟 0～N 分钟，显得更自然">随机延迟 <input type="number" id="apJitter" value="5" min="0" max="60" style="width:60px;"> 分钟</label>
          <span class="grow"></span>
          <button type="button" class="sec" onclick="runAiPlan()">重新生成</button>
          <button type="button" id="apApplyBtn" onclick="applyAiPlan()">加入队列</button>
        </div>
      </div>
    </div>
    <div class="card" id="aiGenCard">
      <div class="card-h"><h3>✨ AI 批量生成文案</h3><span class="sub">一次生成多条候选，勾选满意的加入文案库。需先在「设置」里配置 AI</span></div>
      <form onsubmit="generateTextDrafts(event)">
        <textarea name="topic" id="aiTopic" placeholder="写主题、语气和要求，例如：周末约玩的邀请文案，轻松幽默，中文，每条带一个 emoji，结尾放 https://example.com" aria-label="AI 写作要求" maxlength="2000" required></textarea>
        <div class="row" style="justify-content:space-between;">
          <label class="inline" title="把所选分类里浏览量最高的几条文案作为风格参考发给 AI"><input type="checkbox" id="aiUseExamples" checked> 参考文案库里表现最好的文案风格</label>
          <span class="inline">
            <label class="inline">生成 <input name="count" type="number" value="8" min="1" max="20" required style="width:64px;"> 条</label>
            <button type="submit" id="aiGenBtn">一键生成</button>
          </span>
        </div>
      </form>
      <p id="draftGenerationStatus" class="muted" role="status"></p>
      <div id="aiCandWrap" hidden>
        <div class="filters" style="margin-top:6px;">
          <label class="inline"><input type="checkbox" id="aiCandAll" onchange="toggleAllCandidates(this.checked)"> 全选</label>
          <span class="muted" id="aiCandCount"></span>
          <span style="flex:1"></span>
          <label class="inline">存入文案分类 <select id="draftCategory"><option value="">未分类</option></select></label>
          <button type="button" id="aiCandSaveBtn" onclick="saveSelectedCandidates()" disabled>加入文案库</button>
          <button type="button" class="ghost sm" onclick="clearCandidates()">清空候选</button>
        </div>
        <div id="aiCandidates" class="cand-grid"></div>
      </div>
    </div>
    <div class="card">
      <div class="card-h"><h3>AI 写作</h3><span class="sub">用于文案库里的「AI 生成」</span></div>
      <div id="tabAi">
        <form id="aiSettingsForm" onsubmit="saveAiSettings(event)">
          <div class="fgrid">
            <label class="field"><span class="lbl">AI 服务</span><select name="provider" onchange="changeAiProvider(this.form)">
              <option value="openai">OpenAI</option>
              <option value="gemini">Google Gemini</option>
            </select></label>
            <label class="field"><span class="lbl">API 密钥</span><input name="api_key" type="password" maxlength="512" autocomplete="new-password" placeholder="输入 API 密钥"></label>
            <label class="field"><span class="lbl">模型</span><input name="model" type="text" maxlength="120" required placeholder="输入模型 ID"></label>
          </div>
          <div class="row"><button type="submit">保存 AI 设置</button><span id="aiSettingsStatus" class="muted" role="status"></span></div>
        </form>
      </div>
    </div>
  </section>
  <section id="tabSettings" class="page" hidden>
    
    <div class="card">
      <div class="card-h"><h3>发帖规则与数据备份</h3></div>
      <div class="fgrid">
        <label class="field"><span class="lbl">文案冷却期（天）</span>
          <input type="number" id="sysCooldown" min="0" max="365" step="1">
          <span class="hint">自动取料从文案分类里选文案时，同一账号这么多天内发过的文案不再选；全部都在冷却期时，从最久没发的三分之一里随机选。0 = 关闭</span></label>
      </div>
      <div class="row"><button type="button" onclick="saveSystemSettings()">保存</button><span id="sysMsg" class="muted"></span></div>
      <div class="row" style="margin-top:14px;align-items:center;">
        <b style="font-size:13.5px;">数据库备份</b><span class="muted" id="bkSummary"></span>
        <button type="button" class="sec sm" onclick="backupNow(this)">立即备份</button>
      </div>
      <div id="bkList" class="muted" style="font-size:12.5px;margin-top:6px;"></div>
    </div>
    <div class="card">
      <div class="card-h"><h3>超长视频</h3><span class="sub">自动取料遇到超过时长上限的视频时，移到指定文件夹，保留原来的目录结构</span></div>
      <div class="fgrid">
        <label class="field"><span class="lbl">时长上限（秒）</span>
          <input type="number" id="msMaxSec" min="5" max="14400" step="1"><span class="hint">X 普通账号上限 140 秒（2 分 20 秒）</span></label>
        <label class="field" style="grid-column:span 2;"><span class="lbl">超长视频移到</span>
          <div class="row" style="gap:8px;flex-wrap:nowrap;align-items:center;">
            <input type="hidden" id="msLongDir"><code id="msLongDirShow" class="grow" style="padding:8px 10px;background:var(--line2);border-radius:8px;">未设置（只跳过，不移动）</code>
            <button type="button" class="sec" onclick="openNasModal('longdir', document.getElementById('msLongDir').value)">选择文件夹</button>
            <button type="button" class="ghost sm" id="msLongClear" onclick="document.getElementById('msLongDir').value='';saveMediaSettings()">清除</button></div>
          <span class="hint" id="msLongHint"></span></label>
      </div>
      <div class="row">
        <button type="button" onclick="saveMediaSettings()">保存</button>
        <button type="button" class="sec" id="msMoveBtn" onclick="moveExistingLongVideos()">把已发现的超长视频移过去</button>
        <span id="msMsg" class="muted"></span>
      </div>
    </div>

    <div class="card">
      <div class="card-h"><h3>管理员密码</h3><span class="sub">修改后立即生效；浏览器会要求使用新密码重新登录。</span></div>
      <form class="row" onsubmit="changeAdminPassword(event)" style="align-items:flex-end;">
        <label class="field" style="flex:1;min-width:240px;"><span class="lbl">新密码（至少 12 个字符）</span><input id="adminNewPassword" type="password" minlength="12" maxlength="1024" autocomplete="new-password" required></label>
        <label class="field" style="flex:1;min-width:240px;"><span class="lbl">确认新密码</span><input id="adminConfirmPassword" type="password" minlength="12" maxlength="1024" autocomplete="new-password" required></label>
        <button type="submit">修改管理员密码</button><span id="adminPasswordStatus" class="muted" role="status"></span>
      </form>
    </div>
  </section>

  <!-- ============ 用户管理 ============ -->
  <section id="tabUsers" class="page" hidden>
    <div class="kpis" id="usersKpis"></div>
    <div class="card">
      <div class="card-h">
        <div>
          <h3>多用户与权限管理</h3>
          <span class="sub">支持按角色（管理员 / 运营 / 只读）与模块粒度分配访问权限</span>
        </div>
        <div class="actions">
          <button type="button" class="sec sm" onclick="loadUsers()">刷新</button>
          <button type="button" class="sm" id="btnNewUser" onclick="openUserModal()">+ 新建用户</button>
        </div>
      </div>
      <div class="tscroll">
        <table>
          <thead>
            <tr>
              <th>用户名 / 显示名称</th>
              <th>角色</th>
              <th>模块权限</th>
              <th>状态</th>
              <th>最近登录</th>
              <th style="text-align:right;">操作</th>
            </tr>
          </thead>
          <tbody id="usersTbody"><tr><td colspan="6" class="empty">加载中...</td></tr></tbody>
        </table>
      </div>
    </div>
    <div class="card">
      <div class="card-h"><h3>角色权限说明</h3><span class="sub">新建用户时会自动应用角色默认权限，也可按需勾选具体模块</span></div>
      <div class="grid3" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:12px;">
        <div style="border:1px solid var(--line);border-radius:10px;padding:12px;">
          <div style="font-weight:600;margin-bottom:4px;"><span class="badge ok">管理员 admin</span></div>
          <div class="muted" style="font-size:13px;">拥有全部模块权限，可执行系统设置、备份、用户管理及密码重置。</div>
        </div>
        <div style="border:1px solid var(--line);border-radius:10px;padding:12px;">
          <div style="font-weight:600;margin-bottom:4px;"><span class="badge warn">运营 operator</span></div>
          <div class="muted" style="font-size:13px;">默认可操作发帖、自动取料、文案库、Telegram、队列、历史、账号实况与数据分析；无系统设置与用户管理权限。</div>
        </div>
        <div style="border:1px solid var(--line);border-radius:10px;padding:12px;">
          <div style="font-weight:600;margin-bottom:4px;"><span class="badge">只读 viewer</span></div>
          <div class="muted" style="font-size:13px;">仅可查看已授权模块的数据和记录，所有新增、修改、删除与发送操作均会被服务端拦截。</div>
        </div>
      </div>
    </div>
  </section>

  <!-- 旧版周日历（已停用，仅为兼容保留） -->
  <div id="legacyWeekly" hidden>
    <div id="scheduleTabs" style="display:none;"></div>
    <div id="tabWeekly" style="display:none;">
      <form id="weeklyForm" onsubmit="saveWeeklySlot(event)">
        <select id="weeklyAccount" name="account" onchange="resetWeeklyForm(); loadWeeklySlots()"></select>
        <select id="weeklyDay" name="weekday"><option value="0">周一</option><option value="1">周二</option><option value="2">周三</option><option value="3">周四</option><option value="4">周五</option><option value="5">周六</option><option value="6">周日</option></select>
        <input id="weeklyTime" type="time" name="posting_time" value="09:00">
        <select id="weeklyGroup" name="queue_group"></select>
        <button id="weeklySave" type="submit">添加时段</button>
        <button id="weeklyCancel" type="button" hidden onclick="resetWeeklyForm()">取消编辑</button>
      </form>
      <p id="weeklyStatus"></p>
      <div id="weeklyGrid"></div>
      <input type="checkbox" id="planningAllGroups">
      <div id="planningResults"></div>
    </div>
  </div>

  </div>
</main>
</div>
<div id="toastBox" aria-live="polite"></div>

<div class="modal-bg" id="mediaModal" style="z-index:120;" onclick="if(event.target===this)closeMediaPreview()">
  <div class="modal" style="max-width:820px;">
    <div class="top" style="margin-bottom:12px;">
      <div><h2 style="margin:0;word-break:break-all;" id="mediaModalTitle">素材预览</h2><div class="muted" id="mediaModalFp" style="word-break:break-all;"></div></div>
      <button type="button" class="sec sm" onclick="closeMediaPreview()">关闭</button>
    </div>
    <div id="mediaModalBody" style="text-align:center;"></div>
  </div>
</div>

<div class="modal-bg" id="editPostModal" onclick="if(event.target===this)this.style.display='none'">
  <div class="modal" style="max-width:520px;">
    <h3>编辑推文</h3>
    <form onsubmit="saveEditPost(event)">
      <label class="field"><span class="lbl">发送时间</span><input type="datetime-local" id="editPostAt" required></label>
      <label class="field"><span class="lbl">文案</span><textarea id="editPostContent" rows="5" maxlength="2000"></textarea></label>
      <div class="row" style="justify-content:flex-end;margin-top:12px;"><button type="button" class="sec" onclick="document.getElementById('editPostModal').style.display='none'">取消</button> <button type="submit">保存</button></div>
    </form>
  </div>
</div>
<div class="modal-bg" id="batchReschModal" onclick="if(event.target===this)this.style.display='none'">
  <div class="modal" style="max-width:520px;">
    <h3>批量改期</h3>
    <div id="batchReschCount" class="muted" style="margin-bottom:10px;"></div>
    <form onsubmit="saveBatchResched(event)">
      <label class="field"><span class="lbl">第一条的发送时间</span><input type="datetime-local" id="batchReschStart" required></label>
      <label class="field"><span class="lbl">每条间隔（分钟）</span><input type="number" id="batchReschStep" min="0" max="10080" value="30" required></label>
      <div class="row" style="justify-content:flex-end;margin-top:12px;"><button type="button" class="sec" onclick="document.getElementById('batchReschModal').style.display='none'">取消</button> <button type="submit">改期</button></div>
    </form>
  </div>
</div>
<div class="modal-bg" id="infoModal" onclick="if(event.target===this)this.style.display='none'">
  <div class="modal" style="max-width:640px;">
    <div class="top" style="margin-bottom:12px;">
      <h2 style="margin:0;">提示</h2>
      <button type="button" class="sec sm" onclick="document.getElementById('infoModal').style.display='none'">关闭</button>
    </div>
    <pre class="info" id="infoModalBody"></pre>
  </div>
</div>

<div class="modal-bg" id="userModal" onclick="if(event.target===this)closeUserModal()">
  <div class="modal" style="max-width:600px;">
    <div class="top" style="margin-bottom:12px;">
      <h2 style="margin:0;" id="userModalTitle">新建用户</h2>
      <button type="button" class="sec sm" onclick="closeUserModal()">关闭</button>
    </div>
    <form id="userForm" onsubmit="saveUserForm(event)">
      <input type="hidden" id="umId">
      <div class="fgrid" style="grid-template-columns:1fr 1fr;gap:12px;">
        <label class="field"><span class="lbl">用户名（登录账号）</span>
          <input type="text" id="umUsername" pattern="[a-zA-Z0-9_.-]{2,32}" placeholder="如 ops_alice" required>
          <span class="hint">2–32 位字母、数字或 _ . -</span>
        </label>
        <label class="field"><span class="lbl">显示名称</span>
          <input type="text" id="umDisplayName" maxlength="64" placeholder="如 Alice（运营）">
        </label>
        <label class="field" id="umPasswordWrap"><span class="lbl">初始密码（至少 8 位）</span>
          <input type="password" id="umPassword" minlength="8" maxlength="1024" autocomplete="new-password">
        </label>
        <label class="field"><span class="lbl">角色</span>
          <select id="umRole" onchange="onUserRoleChange()">
            <option value="operator">运营 (operator)</option>
            <option value="viewer">只读 (viewer)</option>
            <option value="admin">管理员 (admin)</option>
          </select>
        </label>
      </div>
      <div style="margin-top:12px;">
        <div class="row" style="justify-content:space-between;align-items:center;margin-bottom:6px;">
          <span class="lbl" style="margin:0;">可访问模块权限</span>
          <span style="display:flex;gap:6px;">
            <button type="button" class="ghost sm" onclick="resetRoleDefaultPerms()">恢复角色默认</button>
            <button type="button" class="ghost sm" onclick="selectAllUserPerms(true)">全选</button>
            <button type="button" class="ghost sm" onclick="selectAllUserPerms(false)">清空</button>
          </span>
        </div>
        <div id="umPermsGrid" style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px;padding:10px;border:1px solid var(--line);border-radius:8px;"></div>
      </div>
      <div class="row" style="margin-top:12px;justify-content:space-between;align-items:center;">
        <label style="display:flex;align-items:center;gap:6px;font-size:14px;">
          <input type="checkbox" id="umEnabled" checked> 启用该账号
        </label>
        <div style="display:flex;gap:8px;">
          <button type="button" class="sec" onclick="closeUserModal()">取消</button>
          <button type="submit" id="umSaveBtn">保存</button>
        </div>
      </div>
    </form>
  </div>
</div>

<div class="modal-bg" id="userPwdModal" onclick="if(event.target===this)closeUserPwdModal()">
  <div class="modal" style="max-width:440px;">
    <div class="top" style="margin-bottom:12px;">
      <h2 style="margin:0;" id="userPwdTitle">重置用户密码</h2>
      <button type="button" class="sec sm" onclick="closeUserPwdModal()">关闭</button>
    </div>
    <form onsubmit="saveUserPwd(event)">
      <input type="hidden" id="upmId">
      <div class="field"><span class="lbl" id="upmHint">新密码（至少 8 位）</span>
        <input type="password" id="upmPassword" minlength="8" maxlength="1024" autocomplete="new-password" required>
      </div>
      <div class="field" style="margin-top:10px;"><span class="lbl">确认新密码</span>
        <input type="password" id="upmConfirm" minlength="8" maxlength="1024" autocomplete="new-password" required>
      </div>
      <div class="row" style="margin-top:14px;justify-content:flex-end;">
        <button type="button" class="sec" onclick="closeUserPwdModal()">取消</button>
        <button type="submit">确认重置</button>
      </div>
    </form>
  </div>
</div>

<div class="modal-bg" id="nasModal">
  <div class="modal" style="max-width:960px;">
    <div class="top" style="margin-bottom:10px;">
      <div>
        <h2 style="margin:0;">素材库</h2>
        <div class="muted" id="nasCurPath">/</div>
      </div>
      <div style="display:flex;gap:8px;">
        <button type="button" class="sec" id="nasMkdirBtn" onclick="nasMkdir()" hidden>+ 新建文件夹</button>
        <button type="button" class="sec" onclick="loadNasDir(nasParent)">返回上级</button>
        <button type="button" class="sec" onclick="closeNasModal()">关闭</button>
      </div>
    </div>
    <div id="nasList" style="max-height:55vh;overflow:auto;border:1px solid #e5e7eb;border-radius:8px;margin-bottom:12px;"></div>
    <div class="top">
      <span class="muted" id="nasSelCount">未选择</span>
      <button type="button" onclick="confirmNasSelect()">确认选择</button>
    </div>
  </div>
</div>

<div class="modal-bg" id="watchPreviewModal" onclick="if(event.target===this)closeWatchPreview()">
  <div class="modal" style="max-width:780px;">
    <div class="top" style="margin-bottom:12px;">
      <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
        <h2 style="margin:0;">预览下一条素材</h2>
        <span id="wpAccountBadge"></span>
        <span id="wpStatusBadge"></span>
        <span class="muted" id="wpIndexLabel" style="font-size:12.5px;"></span>
      </div>
      <button type="button" class="sec" onclick="closeWatchPreview()">关闭</button>
    </div>
    <div id="wpBody" style="min-height:140px;"></div>
    <div id="wpCaptionWrap" style="margin-top:12px;" hidden>
      <div class="lbl" style="margin-bottom:4px;font-size:12.5px;color:var(--text2);">配文预览 <span id="wpCaptionHint" class="muted"></span></div>
      <textarea id="wpCaption" rows="3" style="width:100%;"></textarea>
    </div>
    <div class="top" style="margin-top:14px;gap:8px;flex-wrap:wrap;">
      <div style="display:flex;gap:8px;align-items:center;">
        <button type="button" class="sec" id="wpPrevBtn" onclick="stepWatchPreview(-1)" hidden>← 上一个</button>
        <button type="button" class="sec" id="wpNextBtn" onclick="stepWatchPreview(1)" hidden>看下一个 →</button>
      </div>
      <div style="display:flex;gap:8px;align-items:center;margin-left:auto;">
        <span id="wpRunningHint" class="muted" style="font-size:12.5px;" hidden>规则运行中（暂停后可在此手动选发）</span>
        <button type="button" class="sec" id="wpPauseBtn" onclick="pauseAndKeepPreview()" hidden>暂停并手动挑选</button>
        <button type="button" id="wpSendBtn" onclick="sendWatchCandidate()" hidden>发送这一条</button>
      </div>
    </div>
  </div>
</div>

<div class="modal-bg" id="repostModal">
  <div class="modal" style="max-width:560px;">
    <div class="top" style="margin-bottom:12px;">
      <h2 style="margin:0;">一键重发到队列分组</h2>
      <button type="button" class="sec" onclick="closeRepostModal()">关闭</button>
    </div>
    <form onsubmit="confirmRepost(event)">
      <div class="muted" id="repostMediaInfo" style="margin-bottom:10px;"></div>
      <div class="row" style="margin-top:0;">
        <label style="font-size:14px;">放到哪个队列分组：
          <select id="repostGroup"></select>
        </label>
        <input type="text" id="repostNewGroup" placeholder="或输入新分组名..." style="width:150px;">
      </div>
      <div class="row">
        <label style="font-size:14px;">发布账号：<select id="repostAccount"></select></label>
        <label style="font-size:14px;">排期时间：<input type="datetime-local" id="repostAt" required></label>
      </div>
      <div class="row">
        <textarea id="repostContent" placeholder="推文文案（可留空发纯视频/图片）"></textarea>
      </div>
      <div class="row">
        <label style="font-size:14px;">发送延迟(分)：<input type="number" id="repostJitter" value="3" min="0" style="width:60px;"></label>
        <label style="display:none;">保留(小时,0=不删)：<input type="number" id="repostDelHrs" value="0" min="0" style="width:60px;"></label>
        <label style="display:none;">删帖延迟(分)：<input type="number" id="repostDelJitter" value="30" min="0" style="width:60px;"></label>
      </div>
      <div class="row" style="justify-content:flex-end;">
        <button type="submit">确认重发并放入队列</button>
      </div>
    </form>
  </div>
</div>

<script>
// ---------- UI helpers ----------
function esc(s) { return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }
const UI_LANG = '__UI_LANG__';
function setUiLang(lang) { location.href = '/?lang=' + encodeURIComponent(lang) + location.hash; }
function fmtNum(n) {
  n = Number(n) || 0;
  if (UI_LANG.startsWith('zh')) return n >= 10000 ? (n / 10000).toFixed(n >= 100000 ? 0 : 1) + '万' : n.toLocaleString();
  return n >= 10000 ? (n / 1000).toFixed(n >= 100000 ? 0 : 1) + 'k' : n.toLocaleString();
}
function fmtDt(s) { return (s || '').replace('T', ' ').slice(0, 16); }
function relDay(s) {
  if (!s) return '';
  const d = s.slice(0, 10);
  const now = new Date();
  const pad = x => String(x).padStart(2, '0');
  const ymd = dt => `${dt.getFullYear()}-${pad(dt.getMonth() + 1)}-${pad(dt.getDate())}`;
  const t = new Date(now); t.setDate(now.getDate() + 1);
  if (d === ymd(now)) return '今天 ' + s.slice(11, 16);
  if (d === ymd(t)) return '明天 ' + s.slice(11, 16);
  return s.slice(5, 16).replace('T', ' ');
}
function toast(msg, type = 'info') {
  const box = document.getElementById('toastBox');
  if (!box) return;
  const t = document.createElement('div');
  t.className = 'toast ' + type;
  t.textContent = msg;
  box.append(t);
  setTimeout(() => { t.classList.add('out'); setTimeout(() => t.remove(), 300); }, type === 'error' ? 6000 : 3200);
}
function showInfo(msg) {
  document.getElementById('infoModalBody').textContent = msg;
  document.getElementById('infoModal').style.display = 'flex';
}
window.alert = function (m) {
  const s = String(m ?? '');
  if (s.length > 140 || s.includes('\n\n')) { showInfo(s); return; }
  toast(s, /失败|错误|无法|请先|请输入|请至少|请进入|error|fail|invalid|could not|cannot|unable|not found|missing|timed out|first\b/i.test(s) ? 'error' : (/已|成功|saved|added|updated|deleted|removed|created|finished|synced|sent|copied|moved|replaced|reset|connected|enabled|paused|resumed|cleared|refreshed|linked/i.test(s) ? 'success' : 'info'));
};

// ---------- pagination ----------
const PAGERS = {};
const PAGER_RENDER = {
  text: () => renderTextAssets(),
  queue: () => renderPostsTable(),
  hist: () => renderHistoryTable(),
  ana: () => renderAnalyticsRows(),
};
function pageSlice(key, rows, sig) {
  const st = PAGERS[key] || (PAGERS[key] = { page: 1, sig: null, size: 25 });
  if (st.sig !== sig) { st.sig = sig; st.page = 1; }
  const pages = Math.max(1, Math.ceil(rows.length / st.size));
  if (st.page > pages) st.page = pages;
  const el = document.getElementById(key + 'Pager');
  if (el) {
    if (rows.length <= 10) el.innerHTML = '';
    else el.innerHTML = `
      <span class="muted">共 ${rows.length} 条</span>
      <select onchange="setPageSize('${key}', this.value)">${[10, 25, 50, 100].map(n => `<option value="${n}" ${n === st.size ? 'selected' : ''}>每页 ${n} 条</option>`).join('')}</select>
      <button type="button" class="sec sm" ${st.page <= 1 ? 'disabled' : ''} onclick="gotoPage('${key}', -1)">上一页</button>
      <span class="muted">${st.page} / ${pages}</span>
      <button type="button" class="sec sm" ${st.page >= pages ? 'disabled' : ''} onclick="gotoPage('${key}', 1)">下一页</button>`;
  }
  return { rows: rows.slice((st.page - 1) * st.size, st.page * st.size), offset: (st.page - 1) * st.size };
}
function gotoPage(key, delta) {
  PAGERS[key].page += delta;
  PAGER_RENDER[key]();
  const el = document.getElementById(key + 'Pager');
  if (el) el.closest('.card').scrollIntoView({ behavior: 'smooth', block: 'start' });
}
function setPageSize(key, size) {
  PAGERS[key].size = Number(size) || 25;
  PAGERS[key].page = 1;
  PAGER_RENDER[key]();
}

// ---------- composer ----------
function updateCharCount(el) {
  const n = el.value.length;
  document.getElementById('cnt').innerText = n;
  const longest = Math.max(0, ...el.value.replace(/\r\n/g, '\n').split(/\n\s*---\s*\n/).map(s => s.trim().length));
  const platform = accPlatform(document.getElementById('mAccount').value);
  document.getElementById('cntWrap').classList.toggle('over', platform === 'x' && longest > 280);
  updateBatchUi();
}
function updateBatchUi() {
  const wrap = document.getElementById('batchWrap');
  const sum = document.getElementById('batchSummary');
  const sub = document.getElementById('submitSummary');
  if (!wrap || !sum || !sub) return;
  const n = batchItems.length;
  wrap.hidden = !n;
  const first = n ? batchItems[0].scheduledAt : document.getElementById('mStart').value;
  if (n) {
    const media = batchItems.filter(i => i.file || i.nasItem).length;
    sum.textContent = `共 ${n} 条（${media} 条带媒体）。可逐条修改账号、文案和时间。`;
    sub.textContent = `${n} 条 · 第一条 ${fmtDt(first)}${n > 1 ? ' · 最后一条 ' + fmtDt(batchItems[n - 1].scheduledAt) : ''}`;
  } else {
    sum.textContent = '还没有内容。选择素材或按 --- 拆分文案后会出现在这里。';
    const txt = document.getElementById('mText').value.trim();
    sub.textContent = txt ? `1 条纯文字 · 发布于 ${fmtDt(first)}` : '填写文案或选择素材后提交';
  }
}

// ---------- overview ----------
let lastSummary = null;
let currentTab = 'overview';
function refreshAll() {
  loadHealth(); loadAccounts(); loadWatchRules(); loadPosts(); loadSummary();
  if (currentTab === 'history') loadHistory();
  if (currentTab === 'analytics') loadAnalytics();
  if (currentTab === 'text') loadTextAssets();
  if (currentTab === 'overview') renderOverview();
  toast('已刷新');
}
function kpiCard(label, val, sub, extra = '', onclick = '') {
  return `<div class="kpi ${extra} ${onclick ? 'click' : ''}" ${onclick ? `onclick="${onclick}"` : ''}><div class="k-label">${label}</div><div class="k-val">${val}</div>${sub ? `<div class="k-sub">${sub}</div>` : ''}</div>`;
}
function renderBars(el, daily) {
  if (!el) return;
  const maxD = Math.max(1, ...daily.map(d => d.count));
  el.innerHTML = daily.map(d => `<div class="bar-col"><strong>${d.count}</strong><div class="bar ${d.count ? '' : 'zero'}" style="height:${Math.max(3, Math.round(d.count / maxD * 80))}px"></div><span>${d.date.slice(5)}</span></div>`).join('');
}
async function renderOverview() {
  const s = lastSummary;
  if (s) {
    const o = s.overall;
    const views = s.views;
    const likes = s.likes;
    document.getElementById('ovKpis').innerHTML =
      kpiCard('今日已发', o.today_sent, `近 7 天 ${o.d7_sent} 条`) +
      kpiCard('待发', o.pending, '点击查看队列', '', "switchTab('queue')") +
      kpiCard('失败', o.failed, o.failed ? '点击查看失败记录' : '一切正常', o.failed ? 'bad' : '', o.failed ? "showFailed()" : '') +
      kpiCard('累计已发', o.total_sent, `已用指纹 ${o.fp_used} · 超长跳过 ${o.fp_long}`) +
      kpiCard('总浏览', fmtNum(views), `总点赞 ${fmtNum(likes)}`) +
      kpiCard('自动取料', watchRulesCache.filter(r => r.enabled).length + ' / ' + watchRulesCache.length, '运行中 / 全部规则', '', "switchTab('watch')");
    renderBars(document.getElementById('ovDaily'), s.daily);
    document.getElementById('ovAccounts').innerHTML = s.by_account.length ? s.by_account.map(a => `
      <tr><td>${accBadgeHtml(a.account)}</td><td class="num">${a.today_sent}</td><td class="num">${a.d7_sent}</td>
      <td class="num">${a.pending}</td><td class="num" style="color:${a.failed ? 'var(--bad)' : 'inherit'}">${a.failed}</td><td class="num">${fmtNum(a.views)}</td></tr>`).join('')
      : '<tr><td colspan="6" class="empty">暂无账号</td></tr>';
  }
  const rules = watchRulesCache;
  const low = lowStockRules();
  document.getElementById('ovAlerts').innerHTML = low.length ? `<div class="acc-alert" style="margin-bottom:14px;font-size:13.5px;">⚠ 素材快用完了：${low.map(r =>
    `<b>${esc(r.account)}</b>（${esc((r.nas_folder || '').split('/').pop())}，剩 ${r.stock.remaining} 条，约 ${r.stock.days_left} 天）`).join('、')}。请往文件夹里补充新素材。</div>` : '';
  document.getElementById('ovRules').innerHTML = rules.length ? rules.map(r => `
    <div class="list-item">
      ${r.enabled && r.ai && r.ai.active ? `<span class="badge purple">AI 排期中</span>` : `<span class="badge ${r.enabled ? 'ok' : 'gray'}"><span class="dot"></span>${r.enabled ? '运行中' : '已暂停'}</span>`}
      <div class="body"><div class="title">${accBadgeHtml(r.account)} ${esc(r.nas_folder.split('/').pop() || r.nas_folder)}</div>
        <div class="muted">下次 ${relDay(r.next_run_at)} · 已用 ${r.used_count}${r.stock && r.stock.remaining != null ? ' · ' + stockText(r.stock, true) : ''}${r.last_note ? ' · ' + esc(r.last_note).slice(0, 60) : ''}</div></div>
    </div>`).join('') : '<div class="muted">还没有规则。<a href="javascript:void(0)" onclick="switchTab(\'watch\')">去新建</a></div>';
  try {
    const all = await fetch('/api/posts?queue_group=').then(x => x.json());
    const up = all.filter(p => ['pending', 'running'].includes(p.status)).sort((a, b) => (a.scheduled_at || '').localeCompare(b.scheduled_at || '')).slice(0, 6);
    document.getElementById('ovUpcoming').innerHTML = up.length ? up.map(p => `
      <div class="list-item">
        <span class="when">${relDay(p.scheduled_at)}</span>
        <div class="body"><div class="title">${p.content ? esc(p.content.split('\n')[0]) : '<span class="muted">(纯媒体)</span>'}</div>
          <div class="muted">${accBadgeHtml(p.account)} ${p.file_name ? '· ' + esc(p.file_name) : ''} ${p.status === 'running' ? '· <span class="status-running">发送中</span>' : ''}</div></div>
      </div>`).join('') : '<div class="muted">队列里没有待发内容。自动取料规则会按计划补充。</div>';
  } catch { document.getElementById('ovUpcoming').innerHTML = '<div class="muted">无法加载队列</div>'; }
}
function openMediaPreview(sha, name, postId = null) {
  const box = document.getElementById('mediaModalBody');
  const url = sha ? ('/api/media/' + encodeURIComponent(sha) + '/file') : (postId ? ('/api/posts/' + postId + '/file') : '');
  if (!url) return;
  box.innerHTML = isVideoFile(name) || !name
    ? `<video src="${url}" controls autoplay playsinline style="max-width:100%;max-height:70vh;border-radius:8px;background:#000;" onerror="mediaMissing(this)"></video>`
    : `<img src="${url}" style="max-width:100%;max-height:70vh;border-radius:8px;" onerror="mediaMissing(this)">`;
  document.getElementById('mediaModalTitle').textContent = name || '素材预览';
  document.getElementById('mediaModalFp').textContent = sha ? ('指纹 ' + sha) : '本地素材文件';
  document.getElementById('mediaModal').style.display = 'flex';
}
function openNasMediaPreview(relPath, name) {
  const box = document.getElementById('mediaModalBody');
  const url = '/api/nas-media/file?subpath=' + encodeURIComponent(relPath);
  box.innerHTML = isVideoFile(name || relPath)
    ? `<video src="${url}" controls autoplay playsinline style="max-width:100%;max-height:70vh;border-radius:8px;background:#000;" onerror="mediaMissing(this)"></video>`
    : `<img src="${url}" style="max-width:100%;max-height:70vh;border-radius:8px;" onerror="mediaMissing(this)">`;
  document.getElementById('mediaModalTitle').textContent = name || '素材预览';
  document.getElementById('mediaModalFp').textContent = 'NAS 素材：/' + relPath;
  document.getElementById('mediaModal').style.display = 'flex';
}
function renderMediaThumbHtml({ sha = '', postId = null, name = '', imagePath = '' }) {
  const hasMedia = Boolean(sha || imagePath);
  if (!hasMedia) return '';
  const displayName = name || (imagePath ? imagePath.split('/').pop() : '');
  const thumbUrl = sha ? `/api/media/${encodeURIComponent(sha)}/thumb` : `/api/posts/${postId}/thumb`;
  const isVid = isVideoFile(displayName || imagePath);
  const shaArg = esc(sha || '').replace(/'/g, "\\'");
  const nameArg = esc(displayName || '').replace(/'/g, "\\'");
  const pidArg = postId ? Number(postId) : 'null';
  return `<div class="thumb" onclick="openMediaPreview('${shaArg}', '${nameArg}', ${pidArg})" title="点击预览 / 播放">${isVid ? '<span class="play">▶</span>' : ''}<img loading="lazy" src="${thumbUrl}" alt="" onerror="this.parentElement.classList.add('none');this.remove();"></div>`;
}
function renderMediaCellHtml({ sha = '', postId = null, name = '', imagePath = '', fpUseCount = 0, emptyText = '<span class="muted">纯文字</span>' }) {
  const hasMedia = Boolean(sha || imagePath);
  if (!hasMedia) return emptyText;
  const displayName = name || (imagePath ? imagePath.split('/').pop() : '素材');
  const thumbHtml = renderMediaThumbHtml({ sha, postId, name: displayName, imagePath });
  const fpHtml = sha
    ? `<div class="fp" title="${esc(sha)}（点击复制完整指纹）" onclick="copyFp('${esc(sha)}')">指纹 ${esc(sha.slice(0, 12))}${fpUseCount > 1 ? ` · 发过 ${fpUseCount} 次` : ''}</div>`
    : '';
  return `<div style="display:flex;gap:10px;align-items:center;">${thumbHtml}<div style="min-width:0;word-break:break-all;"><div>${esc(displayName)}</div>${fpHtml}</div></div>`;
}
function mediaMissing(el) {
  const d = document.createElement('div');
  d.className = 'muted';
  d.textContent = '找不到素材文件，可能已从 NAS 移走或删除';
  el.replaceWith(d);
}
function closeMediaPreview() {
  document.getElementById('mediaModalBody').innerHTML = '';
  document.getElementById('mediaModal').style.display = 'none';
}
async function copyFp(sha) {
  try { await navigator.clipboard.writeText(sha); toast('已复制指纹', 'success'); }
  catch { showInfo('完整指纹：\n\n' + sha); }
}
function showFailed() {
  switchTab('queue');
  document.getElementById('qFilterStatus').value = 'failed';
  if (activeQueueGroup) selectQueueGroup(''); else { renderPostsTable(); renderCalendar(); }
}

let accountsList = [];
let accountsMeta = {};
const X_LOGO_SVG = '<svg class="plat-ico" viewBox="0 0 24 24" fill="currentColor"><path d="M18.244 2.25h3.308l-7.227 8.26 8.502 11.24H16.17l-5.214-6.817L4.99 21.75H1.68l7.73-8.835L1.254 2.25H8.08l4.713 6.231zm-1.161 17.52h1.833L7.084 4.126H5.117z"/></svg>';
const BSKY_LOGO_SVG = '<svg class="plat-ico" viewBox="0 0 600 530" fill="#0284c7"><path d="m135.72 44.03c66.496 49.921 138.02 151.14 164.28 205.46 26.262-54.316 97.782-155.54 164.28-205.46 47.98-36.021 125.72-63.892 125.72 24.795 0 17.712-10.155 148.79-16.111 170.07-20.703 73.984-96.144 92.854-163.25 81.433 117.3 19.964 147.14 86.092 82.697 152.22-122.39 125.59-175.91-31.511-189.63-71.766-2.514-7.3797-3.6904-10.832-3.7077-7.8964-0.0174-2.9357-1.1937 0.51669-3.7077 7.8964-13.714 40.255-67.233 197.36-189.63 71.766-64.444-66.128-34.605-132.26 82.697-152.22-67.108 11.421-142.55-7.4491-163.25-81.433-5.9562-21.282-16.111-152.36-16.111-170.07 0-88.687 77.742-60.816 125.72-24.795z"/></svg>';
const TG_LOGO_SVG = '<svg class="plat-ico" viewBox="0 0 24 24" fill="#0088cc"><path d="M12 2C6.48 2 2 6.48 2 12s4.48 10 10 10 10-4.48 10-10S17.52 2 12 2zm4.64 6.8c-.15 1.58-.8 5.42-1.13 7.19-.14.75-.42 1-.68 1.03-.58.05-1.02-.38-1.58-.75-.88-.58-1.38-.94-2.23-1.5-.99-.65-.35-1.01.22-1.59.15-.15 2.71-2.48 2.76-2.69.01-.03.01-.14-.07-.2-.08-.06-.19-.04-.27-.02-.12.03-1.99 1.27-5.62 3.72-.53.36-1.01.54-1.44.53-.47-.01-1.38-.27-2.06-.49-.83-.27-1.49-.42-1.43-.88.03-.24.37-.49 1.02-.74 3.99-1.74 6.65-2.89 7.99-3.45 3.81-1.58 4.6-1.85 5.12-1.86.11 0 .37.03.54.17.14.12.18.28.2.45-.01.06.01.24 0 .38z"/></svg>';
const THREADS_LOGO_SVG = '<svg class="plat-ico" viewBox="0 0 24 24" fill="currentColor"><path d="M12.186 24h-.007c-3.581-.024-6.334-1.205-8.184-3.509C2.35 18.44 1.5 15.586 1.472 12.01v-.017c.03-3.579.879-6.43 2.525-8.482C5.845 1.205 8.6.024 12.18 0h.014c2.746.02 5.043.725 6.826 2.098 1.677 1.29 2.858 3.13 3.509 5.467l-2.04.569c-1.104-3.96-3.898-5.984-8.304-6.015-2.91.022-5.11.936-6.54 2.717C4.307 6.504 3.616 8.914 3.59 12c.025 3.086.718 5.496 2.057 7.164 1.43 1.783 3.631 2.698 6.54 2.717 2.623-.02 4.358-.631 5.8-2.045 1.647-1.613 1.618-3.593 1.09-4.798-.31-.71-.873-1.3-1.634-1.75-.192 1.352-.622 2.446-1.284 3.272-.886 1.102-2.14 1.704-3.73 1.79-1.202.065-2.361-.218-3.259-.801-1.063-.689-1.685-1.74-1.752-2.964-.065-1.19.408-2.285 1.33-3.082.88-.76 2.119-1.207 3.583-1.291a13.853 13.853 0 0 1 3.02.142c-.126-.742-.375-1.332-.75-1.757-.513-.586-1.308-.883-2.359-.89h-.029c-.844 0-1.992.232-2.721 1.32L7.734 7.847c.98-1.454 2.568-2.256 4.478-2.256h.044c3.194.02 5.097 1.975 5.287 5.388.108.046.216.094.321.142 1.49.7 2.58 1.761 3.154 3.07.797 1.82.871 4.79-1.548 7.158-1.85 1.81-4.094 2.628-7.277 2.65zm1.003-11.69c-.242 0-.487.007-.739.021-1.836.103-2.98.946-2.916 2.143.067 1.256 1.452 1.839 2.784 1.767 1.224-.065 2.818-.543 3.086-3.71a10.5 10.5 0 0 0-2.215-.221z"/></svg>';
const BUFFER_LOGO_SVG = '<svg class="plat-ico" viewBox="0 0 24 24" fill="#2c4bff" title="via Buffer"><path d="M12 2L2 7l10 5 10-5-10-5zm0 7.5L2 12l10 5 10-5-10-2.5zm0 5L2 17l10 5 10-5-10-2.5z"/></svg>';
const PLATFORM_NAMES = {
  x: 'X', bsky: 'Bluesky', telegram: 'Telegram', instagram: 'Instagram', facebook: 'Facebook Pages',
  threads: 'Threads', linkedin: 'LinkedIn', tiktok: 'TikTok',
};
const PLATFORM_TEXT_ICONS = {
  x: '𝕏', bsky: '🦋', telegram: '✈', instagram: '📷', facebook: '📘',
  threads: '🧵', linkedin: '💼', tiktok: '🎵',
};
function platformLogoSvg(platform) {
  if (platform === 'bsky') return BSKY_LOGO_SVG;
  if (platform === 'x') return X_LOGO_SVG;
  if (platform === 'telegram') return TG_LOGO_SVG;
  if (platform === 'threads') return THREADS_LOGO_SVG;
  return '';
}
function accPlatform(name) {
  return accountsMeta[name]?.platform || 'x';
}
function accLabel(name) {
  if (!name) return '';
  const p = accPlatform(name);
  const ico = PLATFORM_TEXT_ICONS[p] || '◎';
  return `${ico} ${name} (${PLATFORM_NAMES[p] || '社交账号'})`;
}
function accAvatarHtml(url, name) {
  const ch = esc((String(name || '?').trim().slice(0, 1) || '?').toUpperCase());
  if (!url) return `<span class="acc-mini-ava">${ch}</span>`;
  const safeCh = ch.replace(/'/g, "\\'");
  return `<img class="acc-mini-ava" src="${esc(url)}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.replaceWith(Object.assign(document.createElement('span'),{className:'acc-mini-ava',textContent:'${safeCh}'}))">`;
}
function accProfileUrl(a) {
  if (!a || !a.name) return '';
  if (a.external_link) return a.external_link;
  if (a.platform === 'bsky') return 'https://bsky.app/profile/' + encodeURIComponent(a.bsky_handle || a.name);
  if (a.platform === 'threads') return 'https://www.threads.net/@' + encodeURIComponent(a.name);
  return 'https://x.com/' + encodeURIComponent(a.name);
}
function tgProfileUrl(chatId) {
  const s = String(chatId || '').trim();
  if (s.startsWith('@') && s.length > 1) return 'https://t.me/' + encodeURIComponent(s.slice(1));
  const m = s.match(/^-100(\d+)$/);
  if (m) return 'https://t.me/c/' + m[1];
  return '';
}
function tgChatLinkHtml(chatId, label) {
  const txt = esc(label || chatId || '');
  const u = tgProfileUrl(chatId);
  return u ? `<a class="acc-link" href="${esc(u)}" target="_blank" rel="noopener" title="打开 Telegram 群/频道" onclick="event.stopPropagation()">${txt}</a>` : txt;
}
function accBadgeHtml(name, asLink = true) {
  if (!name) return '';
  const platform = accPlatform(name);
  const icon = platformLogoSvg(platform);
  const platformText = icon ? '' : '<span class="muted">' + esc(PLATFORM_NAMES[platform]) + '</span> ';
  const bufferIcon = accountsMeta[name]?.buffer_channel_id ? BUFFER_LOGO_SVG : '';
  const tag = '<span class="acc-tag">' + icon + platformText + esc(name) + bufferIcon + '</span>';
  if (!asLink) return tag;
  const meta = accountsMeta[name] || { name, platform };
  const url = accProfileUrl(meta);
  return url ? `<a class="acc-link" href="${esc(url)}" target="_blank" rel="noopener" title="打开账号主页" onclick="event.stopPropagation()">${tag}</a>` : tag;
}
const ACCOUNT_SELECT_IDS = new Set([
  'mAccount', 'watchAccount', 'qFilterAcc', 'histFilterAcc', 'anaAccount',
  'hmAccount', 'apAccount', 'repostAccount', 'analysisSourceAccount', 'tgChat', 'trChat',
]);
function syncSelectAccountLogo(sel) {
  if (!sel || !ACCOUNT_SELECT_IDS.has(sel.id)) return;
  let badge = sel.previousElementSibling;
  if (!badge || !badge.classList.contains('sel-plat-logo')) {
    const wrap = document.createElement('span');
    wrap.className = 'sel-plat-wrap';
    wrap.style.cssText = 'display:inline-flex;align-items:center;gap:6px;flex:1;min-width:0;';
    sel.parentNode.insertBefore(wrap, sel);
    badge = document.createElement('span');
    badge.className = 'sel-plat-logo';
    badge.style.cssText = 'display:inline-flex;align-items:center;justify-content:center;width:22px;height:22px;border-radius:6px;background:var(--line2);flex:none;';
    wrap.appendChild(badge);
    wrap.appendChild(sel);
  }
  const val = sel.value;
  if (sel.id === 'tgChat' || sel.id === 'trChat') {
    badge.innerHTML = TG_LOGO_SVG;
    badge.hidden = false;
  } else if (!val) {
    badge.hidden = true;
  } else {
    const p = accPlatform(val);
    const svg = platformLogoSvg(p);
    badge.innerHTML = svg || `<span style="font-size:12px;">${esc(PLATFORM_TEXT_ICONS[p] || '◎')}</span>`;
    badge.hidden = false;
  }
}
function syncAllAccountSelectLogos() {
  ACCOUNT_SELECT_IDS.forEach(id => {
    const el = document.getElementById(id);
    if (el) syncSelectAccountLogo(el);
  });
}
document.addEventListener('change', e => {
  if (e.target && e.target.tagName === 'SELECT' && ACCOUNT_SELECT_IDS.has(e.target.id)) {
    syncSelectAccountLogo(e.target);
  }
});
let batchItems = [];
let nasMode = 'manual';
let nasCurrent = '';
let nasParent = '';
let nasSelected = new Map();
let editingWeeklySlot = null;
let textAssetsCache = null;
let textAssetsRequest = 0;

const TAB_META = {
  overview: ['概览', 'tabOverview'], manual: ['新建发帖', 'tabManual'], watch: ['自动取料', 'tabWatch'],
  text: ['文案库', 'tabText'], queue: ['发送队列', 'tabQueue'], history: ['历史记录', 'tabHistory'],
  analytics: ['数据分析', 'tabAnalytics'], settings: ['设置', 'tabSettings'], accounts: ['账号实况', 'tabAccounts'],
  ai: ['AI 工具', 'tabAiMenu'],
  'account-mgr': ['账号管理', 'tabAccountMgr'],
  'archived-accounts': ['历史账号', 'tabArchivedAccounts'],
  users: ['用户管理', 'tabUsers'],
};
let currentUser = null;
let usersCache = [];
let usersMeta = { role_presets: {}, role_labels: {}, module_labels: {}, modules: [] };
// TG-BEGIN
let tgCfg = null, tgCur = '', tgParent = '', tgData = null, tgSel = new Map(), tgJobId = null, tgJobTimer = null;
async function tgJson(url, opts) {
  const r = await fetch(url, opts);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || '操作失败');
  return d;
}
async function tgInit() {
  await tgLoadSettings();
  if (!tgData) tgLoadDir('');
  tgLoadHistory();
  tgLoadRules();
  try { const running = await tgJson('/api/telegram/jobs'); if (running.length && !tgJobId) tgWatchJob(running[0].id); } catch {}
}
async function tgLoadSettings() {
  try { tgCfg = await tgJson('/api/telegram/settings'); } catch (e) { toast(e.message, 'error'); return; }
  document.getElementById('tgBotStatus').innerHTML = tgCfg.has_token
    ? `<span class="badge ok">已连接${tgCfg.bot_username ? ' @' + esc(tgCfg.bot_username) : ''}</span>`
    : '<span class="badge warn">未设置 Token</span>';
  document.getElementById('tgToken').placeholder = tgCfg.has_token ? `已保存 ${tgCfg.token_masked}，留空保持不变` : '在 Telegram 找 @BotFather → /newbot，复制它给的 Token 粘贴到这里';
  const tb = document.getElementById('tgChatsBody');
  tb.innerHTML = tgCfg.chats.length ? tgCfg.chats.map((c, i) => `<tr><td>${tgChatLinkHtml(c.chat_id, c.name)}</td><td><code>${esc(c.chat_id)}</code></td>
    <td style="white-space:nowrap;"><a href="javascript:void(0)" onclick="tgTest(${i})">发测试消息</a> · <a href="javascript:void(0)" onclick="tgRenameChat(${i})">改名</a> · <a href="javascript:void(0)" onclick="tgRemoveChat(${i})" style="color:var(--bad);">删除</a></td></tr>`).join('')
    : '<tr><td colspan="3" class="empty">还没有发送目标。保存 Token 后点「查找机器人所在的群/频道」，或手动添加。</td></tr>';
  const sel = document.getElementById('tgChat');
  const prev = sel.value;
  sel.innerHTML = tgCfg.chats.length ? tgCfg.chats.map(c => `<option value="${esc(c.chat_id)}">✈ ${esc(c.name)} (Telegram)</option>`).join('') : '<option value="">（先添加发送目标）</option>';
  if (prev && tgCfg.chats.some(c => c.chat_id === prev)) sel.value = prev;
  const setupCard = document.getElementById('tgSetupCard');
  if (setupCard) setupCard.open = true;
  renderTelegramAccountsInTable();
  syncAllAccountSelectLogos();
}
async function tgSaveToken() {
  const token = document.getElementById('tgToken').value.trim();
  if (!token) return alert('请先粘贴 Bot Token');
  try {
    await postJson('/api/telegram/settings', { token });
    document.getElementById('tgToken').value = '';
    toast('Token 已保存并验证通过', 'success');
    await tgLoadSettings();
  } catch (e) { alert(e.message); }
}
async function tgSaveChats(chats) {
  try { await postJson('/api/telegram/settings', { chats }); await tgLoadSettings(); } catch (e) { alert(e.message); }
}
function tgAddChat(id, name) {
  const cid = (id ?? document.getElementById('tgNewId').value).trim();
  const nm = (name ?? document.getElementById('tgNewName').value).trim() || cid;
  if (!cid) return alert('请填写 Chat ID');
  const chats = (tgCfg?.chats || []).filter(c => c.chat_id !== cid);
  chats.push({ name: nm, chat_id: cid });
  document.getElementById('tgNewId').value = ''; document.getElementById('tgNewName').value = '';
  tgSaveChats(chats);
}
function tgRenameChat(i) {
  const c = tgCfg.chats[i]; const nm = prompt('新名称', c.name)?.trim();
  if (!nm) return;
  tgSaveChats(tgCfg.chats.map((x, j) => j === i ? { ...x, name: nm } : x));
}
function tgRemoveChat(i) {
  if (!confirm(`删除发送目标「${tgCfg.chats[i].name}」？（发送记录会保留）`)) return;
  tgSaveChats(tgCfg.chats.filter((_, j) => j !== i));
}
async function tgTest(i) {
  try { await postJson('/api/telegram/test', { chat_id: tgCfg.chats[i].chat_id }); toast('测试消息已发出，去 Telegram 看看', 'success'); }
  catch (e) { alert('发送失败：' + e.message); }
}
async function tgDiscover() {
  const box = document.getElementById('tgDiscoverBox');
  box.innerHTML = '<div class="muted" style="margin-bottom:8px;">查找中…</div>';
  try {
    const d = await tgJson('/api/telegram/discover');
    const have = new Set((tgCfg?.chats || []).map(c => c.chat_id));
    window._tgFound = d.chats;
    box.innerHTML = d.chats.length ? `<div style="margin-bottom:10px;">${d.chats.map((c, i) => `<div class="inline" style="margin:4px 0;">
      <span class="acc-tag">${esc({ group: '群', supergroup: '群', channel: '频道', private: '私聊' }[c.type] || c.type)}</span> ${esc(c.title)} <code>${esc(c.chat_id)}</code>
      ${have.has(c.chat_id) ? '<span class="muted">已添加</span>' : `<button type="button" class="sec sm" onclick="tgAddChat(window._tgFound[${i}].chat_id, window._tgFound[${i}].title)">添加</button>`}</div>`).join('')}</div>`
      : '<div class="muted" style="margin-bottom:8px;">没找到。请把机器人拉进群（频道需设为管理员），在群里发一条消息（私聊就给机器人发 /start），再点一次查找。最近 24 小时内的消息才查得到。</div>';
  } catch (e) { box.innerHTML = `<div style="color:var(--bad);margin-bottom:8px;">${esc(e.message)}</div>`; }
}
async function tgLoadDir(subpath) {
  const chat = document.getElementById('tgChat').value || '';
  let d;
  try { d = await tgJson(`/api/telegram/browse?subpath=${encodeURIComponent(subpath || '')}&chat_id=${encodeURIComponent(chat)}`); }
  catch (e) { document.getElementById('tgList').innerHTML = `<div style="color:var(--bad);">${esc(e.message)}</div>`; return; }
  tgData = d; tgCur = d.current; tgParent = d.parent;
  document.getElementById('tgPath').textContent = '/' + d.current;
  document.getElementById('tgUpBtn').disabled = !d.current;
  tgRender();
}
function tgRender() {
  if (!tgData) return;
  const hide = document.getElementById('tgHideSent').checked;
  const box = document.getElementById('tgList');
  const files = tgData.files.filter(f => !(hide && f.sent_at));
  window._tgView = { dirs: tgData.dirs, files };
  let html = tgData.dirs.map((d, i) => {
    const on = tgSel.has('d:' + d.rel_path);
    return `<div class="tg-tile dir ${on ? 'sel' : ''}" onclick="tgLoadDir(window._tgView.dirs[${i}].rel_path)">
      <input type="checkbox" class="tg-ck" ${on ? 'checked' : ''} ${tgCur ? '' : 'disabled title="不能直接发送整个共享文件夹"'} onclick="event.stopPropagation();tgToggle('d',${i},this.checked)">
      <div class="tg-th">📁</div><div class="tg-nm" title="${esc(d.name)}">${esc(d.name)}</div></div>`;
  }).join('');
  html += files.map((f, i) => {
    const on = tgSel.has('f:' + f.rel_path);
    return `<div class="tg-tile ${on ? 'sel' : ''}" onclick="tgToggle('f',${i},!tgSel.has('f:'+window._tgView.files[${i}].rel_path))">
      <input type="checkbox" class="tg-ck" ${on ? 'checked' : ''} onclick="event.stopPropagation();tgToggle('f',${i},this.checked)">
      ${f.sent_at ? `<span class="tg-tag sent" title="${esc(f.sent_at)}">已发</span>` : (f.is_video ? '<span class="tg-tag">视频</span>' : '')}
      <div class="tg-th"><img loading="lazy" src="/api/telegram/thumb?rel=${encodeURIComponent(f.rel_path)}" onerror="this.replaceWith(document.createTextNode('${f.is_video ? '🎬' : '🖼️'}'))"></div>
      <div class="tg-nm" title="${esc(f.name)}">${esc(f.name)}<div class="muted">${f.size_mb} MB${f.size_mb > 49 && f.is_video ? ' · 需压缩' : ''}</div></div></div>`;
  }).join('');
  if (!html) html = `<div class="muted" style="padding:16px;">${tgData.files.length ? '本页文件都已发过（已隐藏）' : '这个目录下没有子文件夹或图片/视频'}</div>`;
  box.innerHTML = html;
  tgUpdateSummary();
}
function tgToggle(kind, i, on) {
  const v = window._tgView;
  const item = kind === 'd' ? v.dirs[i] : v.files[i];
  if (kind === 'd' && !tgCur) return;
  const key = kind + ':' + item.rel_path;
  if (on) tgSel.set(key, { kind, rel_path: item.rel_path, name: item.name, size_mb: item.size_mb || 0 });
  else tgSel.delete(key);
  tgRender();
}
function tgSelectPage(on) {
  (window._tgView?.files || []).forEach(f => { const k = 'f:' + f.rel_path; if (on) tgSel.set(k, { kind: 'f', rel_path: f.rel_path, name: f.name, size_mb: f.size_mb }); else tgSel.delete(k); });
  tgRender();
}
function tgClearSel() { tgSel.clear(); tgRender(); }
function tgUpdateSummary() {
  const items = [...tgSel.values()];
  const files = items.filter(x => x.kind === 'f'), dirs = items.filter(x => x.kind === 'd');
  const mb = files.reduce((s, x) => s + (x.size_mb || 0), 0);
  document.getElementById('tgSelSummary').innerHTML = items.length
    ? `已选 <b>${files.length}</b> 个文件${files.length ? `（${mb.toFixed(1)} MB）` : ''}${dirs.length ? `，<b>${dirs.length}</b> 个整文件夹：${dirs.map(d => '<code>' + esc(d.name) + '</code>').join(' ')}` : ''}`
    : '还没有选择素材';
}
async function tgSend() {
  const chat_id = document.getElementById('tgChat').value;
  if (!chat_id) return alert('请先添加并选择发送目标');
  const items = [...tgSel.values()];
  if (!items.length) return alert('请先在上面选择文件或文件夹');
  const body = {
    chat_id,
    files: items.filter(x => x.kind === 'f').map(x => x.rel_path),
    folders: items.filter(x => x.kind === 'd').map(x => x.rel_path),
    caption: document.getElementById('tgCaption').value,
    album: document.getElementById('tgAlbum').checked,
    caption_each: document.getElementById('tgCaptionEach').checked,
    skip_sent: document.getElementById('tgSkipSent').checked,
    recursive: document.getElementById('tgRecursive').checked,
    compress: document.getElementById('tgCompress').checked,
  };
  const btn = document.getElementById('tgSendBtn');
  btn.disabled = true;
  try {
    const j = await postJson('/api/telegram/send', body);
    tgSel.clear(); tgRender();
    tgWatchJob(j.id);
  } catch (e) { alert(e.message); }
  finally { btn.disabled = false; }
}
function tgWatchJob(id) {
  tgJobId = id;
  clearInterval(tgJobTimer);
  const tick = async () => {
    let j;
    try { j = await tgJson('/api/telegram/jobs/' + id); }
    catch (e) { clearInterval(tgJobTimer); document.getElementById('tgJobBox').innerHTML = `<div class="muted">${esc(e.message)}</div>`; return; }
    const doneN = j.sent + j.failed, pct = Math.round(doneN / Math.max(1, j.total) * 100);
    const running = j.status === 'running';
    const badge = document.getElementById('navBadgeTg');
    badge.hidden = !running; badge.textContent = running ? `${doneN}/${j.total}` : '';
    document.getElementById('tgJobBox').innerHTML = `
      <div><b>${running ? '发送中' : (j.status === 'cancelled' ? '已取消' : '发送完成')}</b> → ${esc(j.chat_name)}：成功 <b>${j.sent}</b>，失败 <b style="${j.failed ? 'color:var(--bad)' : ''}">${j.failed}</b>，共 ${j.total}${j.skipped ? `（另有 ${j.skipped} 个之前已发过，已跳过）` : ''}
        ${running ? ` <a href="javascript:void(0)" onclick="tgCancelJob('${j.id}')" style="margin-left:8px;">停止</a>` : ''}</div>
      <div class="tg-progress"><div style="width:${pct}%"></div></div>
      ${running && j.current ? `<div class="muted">正在处理：${esc(j.current)}</div>` : ''}
      ${j.errors.length ? `<div style="color:var(--bad);font-size:12.5px;white-space:pre-wrap;margin-top:6px;">${j.errors.map(esc).join('\n')}</div>` : ''}`;
    if (!running) { clearInterval(tgJobTimer); tgLoadHistory(); if (tgData) tgLoadDir(tgCur); }
  };
  tick();
  tgJobTimer = setInterval(tick, 2000);
}
async function tgCancelJob(id) {
  try { await postJson(`/api/telegram/jobs/${id}/cancel`, {}); toast('已请求停止，当前这一条发完后停止'); } catch (e) { alert(e.message); }
}
async function tgLoadHistory() {
  let rows = [];
  try { rows = await tgJson('/api/telegram/history?limit=60'); } catch { }
  window._tgHist = rows;
  document.getElementById('tgHistBody').innerHTML = rows.length ? rows.map((r, i) => `<tr>
    <td style="white-space:nowrap;">${esc((r.sent_at || '').replace('T', ' ').slice(0, 16))}</td><td>${tgChatLinkHtml(r.chat_id, r.chat_name || r.chat_id)}</td>
    <td><code>${esc(r.rel_path)}</code></td><td class="num">${r.size_mb ?? ''} MB</td><td class="muted">${esc(r.note || '')}</td>
    <td><a href="javascript:void(0)" onclick="tgForget(${i})" title="删除这条记录后，这个文件可以再次发到该目标">允许重发</a></td></tr>`).join('')
    : '<tr><td colspan="6" class="empty">还没有发送记录</td></tr>';
}
async function tgForget(i) {
  const r = window._tgHist[i];
  try { await tgJson(`/api/telegram/history?chat_id=${encodeURIComponent(r.chat_id)}&rel_path=${encodeURIComponent(r.rel_path)}`, { method: 'DELETE' }); tgLoadHistory(); if (tgData) tgLoadDir(tgCur); }
  catch (e) { alert(e.message); }
}
let tgRules = [], tgEditingRule = null, tgPickingFolder = false;
const TG_UNIT = { minutes: '分钟', hours: '小时', days: '天', weeks: '周', months: '月' };
const TG_ORDER = { random: '随机', name: '按文件名', newest: '最新优先', oldest: '最早优先' };
async function tgLoadRules() {
  try { tgRules = await tgJson('/api/telegram/rules'); } catch (e) { return; }
  const tb = document.getElementById('tgRulesBody');
  tb.innerHTML = tgRules.length ? tgRules.map((r, i) => `<tr>
    <td><b>${esc(r.name || '规则 #' + r.id)}</b><div class="muted">→ ${tgChatLinkHtml(r.chat_id, r.chat_name || r.chat_id)}</div></td>
    <td style="min-width:180px;"><code>/${esc(r.nas_folder)}</code><div class="muted">每次 ${r.per_run} 个 · ${TG_ORDER[r.pick_order] || r.pick_order}${r.recursive ? '' : ' · 不含子文件夹'}</div></td>
    <td style="white-space:nowrap;">${r.schedule_mode === 'slots' ? `每天 ${esc(r.time_slots)}` : `每 ${r.interval_value} ${TG_UNIT[r.interval_unit] || ''}<div class="muted">${activeText(r.active_start, r.active_end)}</div>`}<div class="muted">下次 ${r.enabled ? esc((r.next_run_at || '').replace('T', ' ').slice(5, 16)) : '—'}</div></td>
    <td style="white-space:nowrap;">${r.stock && r.stock.remaining != null ? `${r.stock.remaining} 个${r.stock.days != null ? `<div class="muted" style="${r.stock.days < 3 ? 'color:var(--warn)' : ''}">约够 ${r.stock.days} 天</div>` : ''}` : '<span class="muted">—</span>'}</td>
    <td style="min-width:180px;"><span class="badge ${r.enabled ? 'ok' : 'gray'}"><span class="dot"></span>${r.enabled ? '运行中' : '已暂停'}</span>${r.last_status ? `<div class="muted" style="margin-top:3px;">${esc((r.last_run_at || '').replace('T', ' ').slice(5, 16))} ${esc(r.last_status)}</div>` : ''}</td>
    <td style="white-space:nowrap;"><a href="javascript:void(0)" onclick="tgRuleRun(${i})">立即执行</a> · <a href="javascript:void(0)" onclick="tgRuleToggle(${i})">${r.enabled ? '暂停' : '启用'}</a> · <a href="javascript:void(0)" onclick="tgEditRule(${i})">编辑</a> · <a href="javascript:void(0)" onclick="tgRuleDelete(${i})" style="color:var(--bad);">删除</a></td></tr>`).join('')
    : '<tr><td colspan="6" class="empty">还没有 Telegram 自动取料规则，点右上角「新建规则」。</td></tr>';
}
let accActive = {};
const ACTIVE_DEF = { on: true, start: '08:00', end: '23:30' };
function isAllDay(a, b) { return (a || '00:00') === '00:00' && (b || '23:59') === '23:59'; }
function accActiveOf(key) {
  if (!key) return ACTIVE_DEF;
  return accActive[key] || Object.entries(accActive).find(([k]) => k.toLowerCase() === key.toLowerCase())?.[1] || ACTIVE_DEF;
}
function accActiveText(key) { const a = accActiveOf(key); return a.on ? `${a.start} ~ ${a.end}` : '全天（已关闭限制）'; }
async function loadAccActive() {
  try { accActive = await fetch('/api/account-active-hours', { cache: 'no-store' }).then(r => r.json()) || {}; } catch {}
  updateActiveInfo();
}
function updateActiveInfo() {
  const w = document.getElementById('watchActiveInfo'), wa = document.getElementById('watchAccount');
  if (w && wa) w.textContent = accActiveText(wa.value);
  const t = document.getElementById('trActiveInfo'), tc = document.getElementById('trChat');
  if (t && tc) t.textContent = tc.value ? accActiveText('tg:' + tc.value) : '—';
}
document.addEventListener('change', e => { if (e.target && (e.target.id === 'watchAccount' || e.target.id === 'trChat')) updateActiveInfo(); });
function accActiveCell(key) {
  const a = accActiveOf(key), k = esc(key).replace(/'/g, '&#39;');
  return `<div class="acc-active" data-key="${esc(key)}">
    <label class="switch" title="${a.on ? '只在设定时段内发帖' : '全天 24 小时都会发'}"><input type="checkbox" ${a.on ? 'checked' : ''} onchange="saveAccActive(this)"><span class="slider"></span></label>
    <span class="acc-active-times ${a.on ? '' : 'times-off'}"><input type="time" value="${a.start}" onchange="saveAccActive(this)"> ~ <input type="time" value="${a.end}" onchange="saveAccActive(this)"></span>
    ${a.on ? '' : '<span class="muted" style="font-size:12px;">全天</span>'}
  </div>`;
}
async function saveAccActive(el) {
  const box = el.closest('.acc-active');
  const key = box.getAttribute('data-key');
  const [on] = box.querySelectorAll('input[type=checkbox]');
  const [st, en] = box.querySelectorAll('input[type=time]');
  try {
    const r = await fetch('/api/account-active-hours', { method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ key, on: on.checked, start: st.value || '08:00', end: en.value || '23:30' }) });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || '保存失败');
    accActive[key] = { on: d.on, start: d.start, end: d.end };
    box.outerHTML = accActiveCell(key);
    updateActiveInfo();
    toast('活跃时段已保存，相关取料规则已同步', 'success');
    if (typeof loadWatchRules === 'function') loadWatchRules();
  } catch (e) { alert(e.message || '保存失败'); }
}
function activeText(a, b) { return isAllDay(a, b) ? '全天' : `${esc(a || '00:00')} ~ ${esc(b || '23:59')}`; }
function tgRuleModeUi() {
  if (typeof updateActiveInfo === 'function') updateActiveInfo();
  const slots = document.getElementById('trMode').value === 'slots';
  document.getElementById('trIntervalBox').style.display = slots ? 'none' : 'contents';
  document.getElementById('trSlotsBox').style.display = slots ? 'contents' : 'none';
}
function tgEditRule(i) {
  if (!tgCfg || !tgCfg.chats.length) return alert('请先在上面添加发送目标');
  const r = i == null ? null : tgRules[i];
  tgEditingRule = r ? r.id : null;
  document.getElementById('tgRuleFormTitle').textContent = r ? `编辑规则：${r.name || '#' + r.id}` : '新建 Telegram 自动取料规则';
  document.getElementById('trChat').innerHTML = tgCfg.chats.map(c => `<option value="${esc(c.chat_id)}">${esc(c.name)}</option>`).join('');
  const v = (id, val) => { document.getElementById(id).value = val; };
  const c = (id, val) => { document.getElementById(id).checked = !!val; };
  v('trName', r?.name || ''); v('trChat', r?.chat_id || document.getElementById('tgChat').value || tgCfg.chats[0].chat_id);
  v('trFolder', r?.nas_folder || ''); c('trRecursive', r ? r.recursive : 1);
  v('trPerRun', r?.per_run || 1); v('trOrder', r?.pick_order || 'random');
  v('trNextRun', r?.next_run_at ? r.next_run_at.slice(0, 16) : '');
  v('trMode', r?.schedule_mode || 'interval'); v('trInterval', r?.interval_value ?? 60); v('trUnit', r?.interval_unit || 'minutes');
  v('trSlots', r?.time_slots || '');
  v('trJitter', r?.jitter_mins ?? 3); v('trCaption', r?.caption_pool || '');
  c('trAlbum', r ? r.album : 1); c('trCompress', r ? r.compress : 1); c('trEnabled', r ? r.enabled : 1);
  tgRuleModeUi();
  const f = document.getElementById('tgRuleForm'); f.hidden = false; f.scrollIntoView({ behavior: 'smooth', block: 'center' });
}
function tgCloseRuleForm() { document.getElementById('tgRuleForm').hidden = true; tgEditingRule = null; }
function tgPickFolder() { tgPickingFolder = true; openNasModal('folder', document.getElementById('trFolder').value || tgCur || ''); }
const _tgOrigConfirmNas = confirmNasSelect;
confirmNasSelect = function () {
  if (!tgPickingFolder) return _tgOrigConfirmNas();
  if (!nasCurrent || !nasCurrent.includes('/')) { alert('请进入共享文件夹里面的一个具体子文件夹'); return; }
  document.getElementById('trFolder').value = nasCurrent;
  tgPickingFolder = false;
  closeNasModal();
};
const _tgOrigCloseNas = closeNasModal;
closeNasModal = function () { _tgOrigCloseNas(); setTimeout(() => { tgPickingFolder = false; }, 0); };
async function tgSaveRule() {
  const g = id => document.getElementById(id);
  const body = {
    name: g('trName').value, chat_id: g('trChat').value, nas_folder: g('trFolder').value, recursive: g('trRecursive').checked,
    per_run: g('trPerRun').value, pick_order: g('trOrder').value, next_run_at: g('trNextRun').value || null,
    schedule_mode: g('trMode').value, interval_value: g('trInterval').value, interval_unit: g('trUnit').value,
    time_slots: g('trSlots').value, jitter_mins: g('trJitter').value,
    caption_pool: g('trCaption').value, album: g('trAlbum').checked, compress: g('trCompress').checked, enabled: g('trEnabled').checked,
  };
  if (!body.nas_folder) return alert('请选择 NAS 文件夹');
  try {
    if (tgEditingRule) await tgJson(`/api/telegram/rules/${tgEditingRule}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    else await postJson('/api/telegram/rules', body);
    toast('规则已保存', 'success'); tgCloseRuleForm(); tgLoadRules();
  } catch (e) { alert(e.message); }
}
async function tgRuleRun(i) {
  try { await postJson(`/api/telegram/rules/${tgRules[i].id}/run-now`, {}); toast('已开始发送，稍后看「最近记录」', 'success'); tgLoadRules(); setTimeout(() => { tgLoadRules(); tgLoadHistory(); }, 6000); }
  catch (e) { alert(e.message); }
}
async function tgRuleToggle(i) { try { await postJson(`/api/telegram/rules/${tgRules[i].id}/toggle`, {}); tgLoadRules(); } catch (e) { alert(e.message); } }
async function tgRuleDelete(i) {
  if (!confirm(`删除规则「${tgRules[i].name || '#' + tgRules[i].id}」？发送记录会保留。`)) return;
  try { await tgJson(`/api/telegram/rules/${tgRules[i].id}`, { method: 'DELETE' }); tgLoadRules(); } catch (e) { alert(e.message); }
}
setInterval(() => { if (currentTab === 'watch') tgLoadRules(); }, 15000);
function showManualPlatform(mode) {
  const isTg = mode === 'telegram';
  const sp = document.getElementById('manualSocialPanel');
  const tp = document.getElementById('manualTgPanel');
  if (sp) sp.hidden = isTg;
  if (tp) tp.hidden = !isTg;
  const b1 = document.getElementById('manualModeSocial');
  const b2 = document.getElementById('manualModeTelegram');
  if (b1) { b1.setAttribute('aria-pressed', String(!isTg)); b1.classList.toggle('sec', isTg); }
  if (b2) { b2.setAttribute('aria-pressed', String(isTg)); b2.classList.toggle('sec', !isTg); }
  if (isTg) tgInit();
  syncAllAccountSelectLogos();
}
// TG-END
function hasPerm(mod) {
  if (!currentUser) return true;
  if (currentUser.role === 'admin') return true;
  // AI tools live in their own menu; visible to anyone who can use text generation, analytics or settings
  if (mod === 'ai') return hasPerm('text') || hasPerm('analytics') || hasPerm('settings');
  return Array.isArray(currentUser.permissions) && currentUser.permissions.includes(mod);
}
function firstAllowedTab() {
  if (!currentUser || !Array.isArray(currentUser.permissions) || !currentUser.permissions.length) return 'overview';
  for (const k of ['overview', 'queue', 'history', 'accounts', 'analytics', 'manual', 'watch', 'text', 'ai', 'telegram', 'account-mgr', 'archived-accounts', 'settings', 'users']) {
    if (hasPerm(k)) return k;
  }
  return 'overview';
}
let contentState = {drafts: [], categories: [], accounts: {}, admin: false, timezone: ''};
let contentEditId = 0;
let contentCategoryEditId = 0;
let contentEditVersion = 0;
let contentCategoryVersion = 0;
let contentTargets = [];
let contentSharedMedia = '';
let contentPickerIndex = -1;
let contentEditSession = 0;
const contentDays = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
const contentStatuses = {
  draft: '草稿', review: '待审核', returned: '已退回', approved: '已批准',
  archived: '已归档', removed: '记录已移除', published: '平台已发布',
  platform_failed: '平台拒发', buffer_accepted: '已提交 Buffer'
};
const contentEl = id => document.getElementById(id);

async function contentRequest(url, method = 'GET', data) {
  const options = {method};
  if (data instanceof FormData) options.body = data;
  else if (data !== undefined) {
    options.headers = {'Content-Type': 'application/json'};
    options.body = JSON.stringify(data);
  }
  const response = await fetch(url, options);
  const result = await response.json();
  if (!response.ok) {
    throw new Error(typeof result.detail === 'string' ? result.detail : (result.detail?.[0]?.msg || String(response.status)));
  }
  return result;
}
function contentMessage(message = '') {
  contentEl('contentStatus').textContent = message;
}
async function contentLoad() {
  try {
    contentState = await contentRequest('/api/content');
    contentEl('contentCategoryPanel').hidden = !contentState.admin;
    const categories = new Map(contentState.categories.map(category => [category.id, category.name]));
    const action = (row, label, action) => `<button type="button" class="sec sm" onclick="contentDecide(${row.id}, '${action}', this)">${label}</button>`;
    contentEl('contentItems').innerHTML = contentState.drafts.map(row => {
      const state = row.status;
      const edit = ['draft', 'returned'].includes(state);
      const actions = [
        `<button type="button" class="sec sm" onclick="contentEdit(${row.id})">${edit ? '编辑草稿' : '查看内容'}</button>`,
        edit ? action(row, '提交审核', 'submit') : '',
        state === 'review' ? action(row, '撤回审核', 'withdraw') : '',
        state === 'review' && contentState.admin ? action(row, '批准发布', 'approve') + action(row, '退回修改', 'return') : '',
        edit || state === 'approved' ? action(row, '归档内容', 'archive') : ''
      ];
      const deliveries = row.deliveries.map(item => {
        const status = contentStatuses[item.status] || STATUS_LABELS[item.status] || item.status;
        return `<li>${esc(item.account)} · ${esc(status)}${item.scheduled_at ? ' · ' + esc(item.scheduled_at.slice(0, 16).replace('T', ' ')) : ''}${item.error_msg ? ' · ' + esc(item.error_msg) : ''}</li>`;
      }).join('');
      return `<article class="card">
        <div class="card-h"><h4>${esc(row.data.title || '未命名草稿')}</h4><span class="badge">${esc(contentStatuses[state])}</span></div>
        <p class="muted">${[row.author, categories.get(row.category_id), row.data.targets.map(target => target.account).join(', ')].filter(Boolean).map(esc).join(' · ')}</p>
        ${row.review_note ? `<p>${esc(row.review_note)}</p>` : ''}
        ${row.schedule_error ? `<p class="status-failed">${esc(row.schedule_error)}</p>` : ''}
        ${deliveries ? `<ul>${deliveries}</ul>` : ''}
        <div class="row">${actions.join('')}</div>
      </article>`;
    }).join('') || '<p class="muted">还没有内容草稿。</p>';
    contentEl('contentCategories').innerHTML = contentState.categories.map(category => `<div class="list-item">
      <span>${esc(category.name)} · ${JSON.parse(category.weekdays).map(day => contentDays[day]).join('、')} · ${esc(category.time)} · ${category.enabled ? '已启用' : '已暂停'}</span>
      <button type="button" class="sec sm" onclick="contentEditCategory(${category.id})">编辑主题</button>
    </div>`).join('');
  } catch (error) {
    contentMessage(error.message);
  }
}
async function contentEdit(id) {
  if (!contentState.timezone) await contentLoad();
  if (!contentState.timezone) return;
  const row = contentState.drafts.find(item => item.id === id);
  const data = row?.data || {};
  contentEditSession++;
  contentEditId = id;
  contentEditVersion = row?.version || 0;
  contentTargets = (data.targets || []).map(target => ({...target}));
  contentSharedMedia = data.media || '';
  const form = contentEl('contentEditor');
  form.querySelectorAll('input, textarea, select, button').forEach(element => {
    element.disabled = !!row && !['draft', 'returned'].includes(row.status) && element.id !== 'contentCloseEditor';
  });
  contentEl('contentTitle').value = data.title || '';
  contentEl('contentMain').value = data.content || '';
  contentEl('contentCategory').innerHTML = '<option value="">各账号单独排期</option>' + contentState.categories.map(category =>
    `<option value="${category.id}">${esc(category.name)}</option>`).join('');
  contentEl('contentCategory').value = data.category_id || '';
  contentEl('contentRepeat').value = data.repeat_limit || 0;
  contentEl('contentCooldown').value = data.cooldown_days || 7;
  contentEl('contentTimezone').textContent = contentState.timezone;
  form.hidden = false;
  contentRenderTargets();
  form.scrollIntoView({block: 'nearest'});
}
function contentEditable() {
  const row = contentState.drafts.find(item => item.id === contentEditId);
  return !row || ['draft', 'returned'].includes(row.status);
}
function contentMediaName(ref) {
  return ref?.startsWith('upload:') ? '已上传素材' : (ref || '无素材');
}
function contentRenderTargets() {
  const disabled = contentEditable() ? '' : 'disabled';
  const categoryMode = Boolean(contentEl('contentCategory').value);
  contentEl('contentRepeatFields').hidden = !categoryMode;
  contentEl('contentAccount').innerHTML = Object.entries(contentState.accounts)
    .filter(([account]) => !contentTargets.some(target => target.account === account))
    .map(([account, platform]) => `<option value="${esc(account)}">${esc(account)} · ${esc(platform)}</option>`).join('');
  contentEl('contentSharedMedia').textContent = contentMediaName(contentSharedMedia);
  contentEl('contentTargets').innerHTML = contentTargets.map((target, index) => `<fieldset class="card">
    <legend>${esc(target.account)}</legend>
    <div class="row">
      <label><input type="checkbox" ${target.content == null ? 'checked' : ''} ${disabled} onchange="contentTargets[${index}].content=this.checked?null:document.getElementById('contentMain').value;contentRenderTargets()"> 使用主文案</label>
      <button type="button" class="ghost sm" ${disabled} onclick="contentTargets.splice(${index},1);contentRenderTargets()">移除账号</button>
    </div>
    <label class="field"><span class="lbl">账号文案</span><textarea rows="2" maxlength="30000" ${target.content == null ? 'readonly' : disabled} oninput="contentTargets[${index}].content=this.value">${esc(target.content ?? contentEl('contentMain').value)}</textarea></label>
    ${categoryMode ? '' : `<label class="field"><span class="lbl">发布时间</span><input type="datetime-local" ${disabled} value="${esc(target.scheduled_at?.slice(0, 16) || '')}" onchange="contentTargets[${index}].scheduled_at=this.value"></label>`}
    <div class="row">
      <button type="button" class="sec sm" ${disabled} onclick="contentSetMedia(${index}, null)">使用共享素材</button>
      <button type="button" class="sec sm" ${disabled} onclick="contentPickMedia(${index})">选择 NAS 素材</button>
      <label class="file-btn">上传素材<input type="file" accept="image/*,video/*" ${disabled} onchange="contentUpload(this, ${index})"></label>
      <button type="button" class="ghost sm" ${disabled} onclick="contentSetMedia(${index}, '')">无素材</button>
      <span class="muted">${esc(contentMediaName(target.media ?? contentSharedMedia))}</span>
      ${target.media ?? contentSharedMedia ? `<button type="button" class="ghost sm" onclick="contentPreview(${index})">预览素材</button>` : ''}
    </div>
  </fieldset>`).join('');
}
function contentAddTarget() {
  const account = contentEl('contentAccount').value;
  if (!account) return;
  contentTargets.push({account, content: null, media: null, scheduled_at: null});
  contentRenderTargets();
}
function contentSetMedia(index, ref) {
  if (index === -1) contentSharedMedia = ref;
  else if (contentTargets[index]) contentTargets[index].media = ref;
  contentRenderTargets();
}
function contentPreview(index) {
  const ref = index === -1 ? contentSharedMedia : (contentTargets[index]?.media ?? contentSharedMedia);
  if (!ref) return;
  if (!ref.startsWith('upload:')) {
    openNasMediaPreview(ref, ref.split('/').pop());
    return;
  }
  const url = '/api/content/media?ref=' + encodeURIComponent(ref);
  contentEl('mediaModalBody').innerHTML = isVideoFile(ref)
    ? `<video src="${url}" controls playsinline style="max-width:100%;max-height:70vh"></video>`
    : `<img src="${url}" alt="" style="max-width:100%;max-height:70vh">`;
  contentEl('mediaModalTitle').textContent = '预览素材';
  contentEl('mediaModalFp').textContent = '';
  contentEl('mediaModal').style.display = 'flex';
}
function contentPickMedia(index) {
  contentPickerIndex = index;
  openNasModal('content');
}
async function contentUpload(input, index) {
  const file = input.files[0];
  if (!file) return;
  const session = contentEditSession;
  const account = index === -1 ? null : contentTargets[index]?.account;
  const data = new FormData();
  data.append('media', file);
  input.disabled = true;
  try {
    const result = await contentRequest('/api/content/media', 'POST', data);
    const position = account ? contentTargets.findIndex(target => target.account === account) : -1;
    if (session === contentEditSession && (!account || position >= 0)) contentSetMedia(position, result.ref);
    contentMessage(result.name);
  } catch (error) {
    contentMessage(error.message);
  } finally {
    input.disabled = false;
    input.value = '';
  }
}
async function contentSave(event) {
  event.preventDefault();
  const button = event.submitter;
  button.disabled = true;
  try {
    await contentRequest('/api/content/drafts/' + contentEditId, 'PUT', {
      title: contentEl('contentTitle').value, content: contentEl('contentMain').value,
      media: contentSharedMedia, category_id: Number(contentEl('contentCategory').value) || null,
      repeat_limit: Number(contentEl('contentRepeat').value), cooldown_days: Number(contentEl('contentCooldown').value),
      targets: contentTargets, version: contentEditVersion
    });
    contentEl('contentEditor').hidden = true;
    contentMessage('草稿已保存');
    await contentLoad();
  } catch (error) {
    contentMessage(error.message);
  } finally {
    button.disabled = false;
  }
}
async function contentDecide(id, action, button) {
  const row = contentState.drafts.find(item => item.id === id);
  let note = '';
  if (action === 'return') {
    note = prompt('退回原因', '');
    if (note === null) return;
  }
  if (action === 'approve' && !confirm('确认批准并按计划发布？')) return;
  if (action === 'archive' && !confirm('归档会停止后续轮播，已进入发送队列的帖子仍按计划发布。确认归档？')) return;
  button.disabled = true;
  try {
    await contentRequest('/api/content/drafts/' + id + '/decision', 'POST', {action, note, version: row.version});
    if (contentEditId === id) contentEl('contentEditor').hidden = true;
    contentMessage('');
    await contentLoad();
  } catch (error) {
    contentMessage(error.message);
  } finally {
    button.disabled = false;
  }
}
function contentEditCategory(id) {
  contentCategoryEditId = id;
  const row = contentState.categories.find(category => category.id === id);
  contentCategoryVersion = row?.version || 0;
  const selected = row ? JSON.parse(row.weekdays) : [0,1,2,3,4];
  contentEl('contentCategoryName').value = row?.name || '';
  contentEl('contentCategoryTime').value = row?.time || '09:00';
  contentEl('contentCategoryEnabled').checked = row ? Boolean(row.enabled) : true;
  contentEl('contentWeekdays').innerHTML = contentDays.map((name, index) =>
    `<label><input type="checkbox" name="theme-day" value="${index}" ${selected.includes(index) ? 'checked' : ''}> ${name}</label>`).join('');
  contentEl('contentCategoryEditor').hidden = false;
}
async function contentSaveCategory(event) {
  event.preventDefault();
  event.submitter.disabled = true;
  try {
    await contentRequest('/api/content/categories/' + contentCategoryEditId, 'PUT', {
      name: contentEl('contentCategoryName').value, time: contentEl('contentCategoryTime').value,
      enabled: contentEl('contentCategoryEnabled').checked, version: contentCategoryVersion,
      weekdays: [...contentEl('contentWeekdays').querySelectorAll(':checked')].map(node => Number(node.value))
    });
    contentEl('contentCategoryEditor').hidden = true;
    contentMessage('');
    await contentLoad();
    if (!contentEl('contentEditor').hidden) {
      const select = contentEl('contentCategory');
      const current = select.value;
      select.innerHTML = '<option value="">各账号单独排期</option>' + contentState.categories.map(category =>
        `<option value="${category.id}">${esc(category.name)}</option>`).join('');
      select.value = current;
    }
  } catch (error) {
    contentMessage(error.message);
  } finally {
    event.submitter.disabled = false;
  }
}

function switchTab(tab) {
  if (tab === 'weekly') tab = 'queue';
  if (tab === 'telegram') { switchTab('manual'); showManualPlatform('telegram'); return; }
  if (!TAB_META[tab]) tab = 'overview';
  if (currentUser && !hasPerm(tab)) tab = firstAllowedTab();
  currentTab = tab;
  for (const [key, [, id]] of Object.entries(TAB_META)) {
    document.getElementById(id).hidden = key !== tab;
    const nav = document.getElementById('nav-' + key);
    if (nav) nav.classList.toggle('active', key === tab);
  }
  document.getElementById('pageTitle').textContent = TAB_META[tab][0];
  document.title = TAB_META[tab][0] + ' · AutoSocial';
  try { history.replaceState(null, '', '#' + tab); } catch {}
  window.scrollTo(0, 0);
  if (tab === 'overview') renderOverview();
  if (tab === 'manual') { updateBatchUi(); if (hasPerm('manual')) contentLoad(); }
  if (tab === 'queue') { loadPosts(); loadCalendar(); }
  if (tab === 'analytics') { loadSummary(); loadAnalytics(); loadHeatmap(); }
  if (tab === 'ai') { loadAiSettings(); initAiPlan(); }
  if (tab === 'watch') { loadWatchRules(); tgLoadSettings().then(() => { tgLoadRules(); syncAllAccountSelectLogos(); }); }
  if (tab === 'history') loadHistory();
  if (tab === 'text') loadQueueGroups().then(loadTextAssets);
  if (tab === 'watch') loadQueueGroups();
  if (tab === 'account-mgr' || tab === 'watch') loadAccActive().then(() => { if (tab === 'account-mgr') { loadAccounts(); renderTelegramAccountsInTable(); } });
  if (tab === 'account-mgr') { openBufferModal(); loadAccounts(); loadAnalysisSources(); tgLoadSettings(); }
  if (tab === 'archived-accounts') loadArchivedAccounts();
  if (tab === 'settings') { loadAiSettings(); loadMediaSettings(); loadSystemSettings(); }
  if (tab === 'accounts') loadAccountsLive();
  if (tab === 'users') loadUsers();
}
async function changeAdminPassword(event) {
  event.preventDefault();
  const next = document.getElementById('adminNewPassword').value;
  const confirm = document.getElementById('adminConfirmPassword').value;
  const status = document.getElementById('adminPasswordStatus');
  if (next !== confirm) { status.textContent = '两次输入的新密码不一致。'; return; }
  const button = event.currentTarget.querySelector('button[type="submit"]');
  button.disabled = true;
  status.textContent = '正在保存…';
  try {
    const response = await fetch('/api/admin-password', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ new_password: next }), cache: 'no-store'
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || '修改失败。');
    event.currentTarget.reset();
    status.textContent = '密码已修改。正在重新登录…';
    setTimeout(() => { window.location.reload(); }, 500);
  } catch (error) {
    status.textContent = error.message || '无法修改管理员密码。';
  } finally {
    button.disabled = false;
  }
}
function showAiSettings(data, saved = false) {
  const form = document.getElementById('aiSettingsForm');
  form.dataset.provider = data.provider;
  form.dataset.model = data.model;
  form.dataset.keyConfigured = String(data.key_configured);
  form.elements.provider.value = data.provider;
  form.elements.model.value = data.model;
  form.elements.api_key.value = '';
  form.elements.api_key.placeholder = data.key_configured ? '密钥已配置，留空保留' : '输入 API 密钥';
  document.getElementById('aiSettingsStatus').textContent =
    saved ? '设置已保存。' : (data.key_configured ? 'API 密钥已配置。' : 'API 密钥尚未配置。');
}
function changeAiProvider(form) {
  const provider = form.elements.provider.value;
  const existing = provider === form.dataset.provider;
  form.elements.model.value = (existing && form.dataset.model) ||
    (provider === 'gemini' ? 'gemini-3.8-flash' : 'gpt-4.1-mini');
  form.elements.api_key.value = '';
  form.elements.api_key.placeholder = existing && form.dataset.keyConfigured === 'true'
    ? '密钥已配置，留空保留' : '输入此服务的 API 密钥';
  document.getElementById('aiSettingsStatus').textContent = '';
}
async function loadAiSettings() {
  try {
    const response = await fetch('/api/ai-settings', { cache: 'no-store' });
    if (!response.ok) throw new Error();
    showAiSettings(await response.json());
  } catch {
    document.getElementById('aiSettingsStatus').textContent = '无法读取 AI 设置。';
  }
}
async function saveAiSettings(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const button = form.querySelector('button');
  const status = document.getElementById('aiSettingsStatus');
  button.disabled = true;
  try {
    const response = await fetch('/api/ai-settings', {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(Object.fromEntries(new FormData(form))),
    });
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || '保存失败。');
    showAiSettings(data, true);
  } catch (error) {
    status.textContent = error.message || '无法保存 AI 设置。';
  } finally {
    button.disabled = false;
  }
}
async function importTextPosts(button) {
  const account = document.getElementById('textAccount').value;
  const status = document.getElementById('textAssetStatus');
  if (!account) { status.textContent = '请先选择要同步的账号。'; return; }
  button.disabled = true;
  status.textContent = '正在同步历史帖文…';
  try {
    const response = await fetch('/api/analytics/sync/' + encodeURIComponent(account), { method: 'POST' });
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || '同步失败。');
    await loadTextAssets();
    status.textContent = '已同步 ' + result.updated + ' 条推文。';
  } catch (error) {
    status.textContent = error.message || '同步失败。';
  } finally {
    button.disabled = false;
  }
}
function appendEditableDraft(text, category = '', assetId = null) {
  const container = document.getElementById('aiDrafts');
  const row = document.createElement('div');
  row.className = 'row';
  const editor = document.createElement('textarea');
  editor.value = text;
  editor.setAttribute('aria-label', assetId === null ? '待审核文案' : '编辑文案');
  const categorySelect = document.createElement('select');
  categorySelect.setAttribute('aria-label', '草稿分类');
  fillTextCategoryOptions(categorySelect, '未分类', category);
  const save = document.createElement('button');
  save.type = 'button';
  save.textContent = assetId === null ? '保存此版本' : '保存修改';
  const discard = document.createElement('button');
  discard.type = 'button';
  discard.className = 'sec';
  discard.textContent = '放弃';
  discard.onclick = () => row.remove();
  save.onclick = async () => {
    const status = document.getElementById('textAssetStatus');
    if (!editor.value.trim()) { status.textContent = '请输入文案。'; return; }
    save.disabled = true;
    try {
      await submitTextAsset(editor.value, categorySelect.value, assetId);
      row.remove();
      await loadTextAssets();
    } catch (error) {
      status.textContent = error.message || '保存文案失败。';
      save.disabled = false;
    }
  };
  row.append(editor, categorySelect, save, discard);
  container.append(row);
  return editor;
}
let aiCandidates = [];
function buildAiTopic(topic) {
  if (!document.getElementById('aiUseExamples').checked || !textAssetsCache || !textAssetsCache.length) return topic;
  const examples = [...textAssetsCache].filter(a => a.views > 0).sort((x, y) => y.views - x.views).slice(0, 5)
    .map((a, i) => `${i + 1}. ${a.content.replace(/\s+/g, ' ').slice(0, 220)}`);
  if (!examples.length) return topic;
  let full = topic + '\n\n参考以下表现较好的已有文案的风格和长度，但不要照抄，每条都要是新的写法：\n' + examples.join('\n');
  return full.slice(0, 2000);
}
async function generateTextDrafts(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const button = document.getElementById('aiGenBtn');
  const status = document.getElementById('draftGenerationStatus');
  const body = new FormData(form);
  body.set('topic', buildAiTopic(String(body.get('topic') || '').trim()));
  button.disabled = true;
  const started = Date.now();
  const tick = () => { status.textContent = `正在生成，通常需要 1～2 分钟…（已等待 ${Math.round((Date.now() - started) / 1000)} 秒）`; };
  tick();
  const ticker = setInterval(tick, 1000);
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 260000);
  try {
    const response = await fetch('/api/text-assets/generate', { method: 'POST', body, signal: controller.signal });
    const result = await response.json();
    if (!response.ok) throw new Error(typeof result.detail === 'string' ? result.detail : '请检查主题和数量。');
    const existing = new Set((textAssetsCache || []).map(a => a.content.trim()));
    for (const text of result.drafts) {
      if (aiCandidates.some(c => c.text.trim() === text.trim())) continue;
      aiCandidates.unshift({ text, selected: false, saved: false, dup: existing.has(text.trim()) });
    }
    renderCandidates();
    status.textContent = `生成了 ${result.drafts.length} 条候选。勾选满意的，可直接修改文字，然后点「加入文案库」。`;
    toast('已生成 ' + result.drafts.length + ' 条候选', 'success');
  } catch (error) {
    status.textContent = controller.signal.aborted ? '等待服务器超时，请减少条数后重试。' : (error.message || '生成失败。');
  } finally {
    clearTimeout(timeout);
    clearInterval(ticker);
    button.disabled = false;
  }
}
function renderCandidates() {
  const wrap = document.getElementById('aiCandWrap');
  const box = document.getElementById('aiCandidates');
  wrap.hidden = !aiCandidates.length;
  box.innerHTML = aiCandidates.map((c, i) => `
    <div class="cand ${c.selected ? 'sel' : ''} ${c.saved ? 'saved' : ''}">
      <textarea aria-label="候选文案 ${i + 1}" oninput="aiCandidates[${i}].text=this.value;this.closest('.cand').querySelector('.len').textContent=this.value.length+' / 280'" ${c.saved ? 'disabled' : ''}>${esc(c.text)}</textarea>
      <div class="cand-foot">
        <label class="inline"><input type="checkbox" ${c.selected ? 'checked' : ''} ${c.saved ? 'disabled' : ''} onchange="aiCandidates[${i}].selected=this.checked;renderCandidates()"> 选用</label>
        <span class="len">${c.text.length} / 280</span>
        ${c.dup ? '<span class="badge gray">文案库已有</span>' : ''}
        ${c.saved ? '<span class="badge ok">已加入</span>' : ''}
        <span class="grow"></span>
        ${c.saved ? '' : `<button type="button" class="ghost sm" onclick="useCandidate(${i})">直接发帖</button><button type="button" class="ghost sm" onclick="aiCandidates.splice(${i},1);renderCandidates()">删除</button>`}
      </div>
    </div>`).join('');
  const pending = aiCandidates.filter(c => !c.saved);
  const sel = pending.filter(c => c.selected).length;
  document.getElementById('aiCandCount').textContent = `已选 ${sel} / ${pending.length} 条`;
  document.getElementById('aiCandAll').checked = pending.length > 0 && sel === pending.length;
  const btn = document.getElementById('aiCandSaveBtn');
  btn.disabled = !sel;
  btn.textContent = sel ? `加入文案库（${sel} 条）` : '加入文案库';
}
function toggleAllCandidates(on) {
  aiCandidates.forEach(c => { if (!c.saved) c.selected = on; });
  renderCandidates();
}
function clearCandidates() {
  if (aiCandidates.some(c => !c.saved && c.selected) && !confirm('清空候选？未加入文案库的会被丢弃。')) return;
  aiCandidates = [];
  renderCandidates();
  document.getElementById('draftGenerationStatus').textContent = '';
}
function useCandidate(i) {
  const editor = document.getElementById('mText');
  const text = aiCandidates[i].text;
  if (editor.value.trim() && editor.value !== text && !confirm('替换「新建发帖」里当前的文案？')) return;
  editor.value = text;
  editor.dispatchEvent(new Event('input'));
  switchTab('manual');
}
async function saveSelectedCandidates() {
  const btn = document.getElementById('aiCandSaveBtn');
  const category = document.getElementById('draftCategory').value;
  const todo = aiCandidates.filter(c => c.selected && !c.saved && c.text.trim());
  if (!todo.length) return;
  const tooLong = todo.filter(c => c.text.trim().length > 280).length;
  if (tooLong && !confirm(`有 ${tooLong} 条超过 280 字，X 可能发不出去。仍然保存？`)) return;
  btn.disabled = true;
  let ok = 0, fail = 0;
  for (const c of todo) {
    try { const id = await submitTextAsset(c.text.trim(), category); if (id != null) textJustAdded.add(id); c.saved = true; c.selected = false; ok++; }
    catch { fail++; }
  }
  renderCandidates();
  toast(`已加入文案库 ${ok} 条${fail ? '，失败 ' + fail + ' 条' : ''}${category ? '（分类：' + category + '）' : '（未分类）'}，已在下方列表中标黄`, fail ? 'error' : 'success');
  // show exactly where they went: that category, newest first, no other filters
  const filter = document.getElementById('textFilterCategory');
  filter.value = category;
  if (!category) filter.selectedIndex = [...filter.options].findIndex(o => o.value === '' && o.text.startsWith('未分类'));
  document.getElementById('textSearch').value = '';
  document.getElementById('textPublishedFilter').value = '';
  document.getElementById('textAccount').value = '';
  document.getElementById('textSort').value = 'new';
  await loadTextAssets();
  document.getElementById('textBatchBar').scrollIntoView({ behavior: 'smooth', block: 'start' });
  setTimeout(() => { textJustAdded.clear(); renderTextAssets(); }, 15000);
}
async function loadPlanningSuggestions(explain) {
  const account = document.getElementById('weeklyAccount').value;
  const queue_group = document.getElementById('planningAllGroups').checked ? '' : document.getElementById('weeklyGroup').value;
  const output = document.getElementById('planningResults');
  output.textContent = '正在分析…';
  if (!account) { output.textContent = '请先选择账号。'; return; }
  const params = new URLSearchParams({ account, queue_group, explain });
  try {
    const response = await fetch('/api/planning-suggestions?' + params);
    const data = await response.json();
    if (!response.ok) throw new Error(data.detail || '分析失败。');
    output.replaceChildren();
    const days = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
    const hour = n => String(n).padStart(2, '0') + ':00';
    for (const [key, label] of [['times', '发布时间（服务器时区）'], ['media', '媒体素材'], ['texts', '文案']]) {
      const heading = document.createElement('h3');
      heading.textContent = label;
      output.append(heading);
      if (!data[key].length) {
        const empty = document.createElement('p');
        empty.textContent = '发布后 24–72 小时的可比数据不足。';
        output.append(empty);
        continue;
      }
      const list = document.createElement('ol');
      for (const item of data[key]) {
        const li = document.createElement('li');
        const [day, start] = key === 'times' ? item.label : [];
        const title = key === 'times' ? days[day] + ' ' + hour(start) + '–' + hour(start + 2)
          : (item.file_name || item.label);
        li.textContent = title + ' · ' + item.samples + ' 条样本 · 调整后互动率 ' + (item.score * 100).toFixed(2) + '%';
        if (key === 'times') {
          const use = document.createElement('button');
          use.type = 'button';
          use.className = 'sec';
          use.textContent = '填入时段';
          use.onclick = () => {
            resetWeeklyForm();
            document.getElementById('weeklyDay').value = day;
            document.getElementById('weeklyTime').value = hour(start);
            document.getElementById('weeklyForm').scrollIntoView({block: 'nearest'});
          };
          li.append(' ', use);
        }
        list.append(li);
      }
      output.append(list);
    }
    if (data.summary) {
      const summary = document.createElement('p');
      summary.textContent = data.summary;
      output.append(summary);
    }
  } catch (error) {
    output.textContent = error.message || '分析失败。';
  }
}
async function loadTextAssets() {
  const requestId = ++textAssetsRequest;
  const select = document.getElementById('textAccount');
  const account = select.value;
  select.replaceChildren(new Option('全部账号', ''), ...accountsList.map(name => new Option(accLabel(name), name)));
  select.value = accountsList.includes(account) ? account : '';
  const requestedAccount = select.value;
  const filter = document.getElementById('textFilterCategory');
  const requestedCategory = filter.selectedIndex > 0 ? filter.value : null;
  const canManage = !!requestedCategory;
  document.getElementById('deleteTextCategory').disabled = !canManage;
  document.getElementById('renameTextCategory').disabled = !canManage;
  const tbody = document.getElementById('textAssetRows');
  const status = document.getElementById('textAssetStatus');
  textAssetsCache = null;
  tbody.replaceChildren();
  status.textContent = '';
  try {
    const params = new URLSearchParams({ account: requestedAccount });
    if (requestedCategory !== null) params.set('category', requestedCategory);
    const response = await fetch('/api/text-assets?' + params);
    if (!response.ok) throw new Error();
    const assets = await response.json();
    if (requestId !== textAssetsRequest) return;
    textAssetsCache = assets;
    renderTextAssets();
  } catch {
    if (requestId === textAssetsRequest) status.textContent = '无法加载文本素材。';
  }
}
function renderTextAssets() {
  if (textAssetsCache === null) return;
  const keyword = document.getElementById('textSearch').value.trim().toLowerCase();
  const publication = document.getElementById('textPublishedFilter').value;
  const assets = textAssetsCache.filter(asset =>
    asset.content.toLowerCase().includes(keyword) &&
    (!publication || (publication === 'published' ? asset.published > 0 : asset.published === 0))
  );
  if (document.getElementById('textSort').value === 'new') assets.sort((a, b) => b.id - a.id);
  const tbody = document.getElementById('textAssetRows');
  const status = document.getElementById('textAssetStatus');
  tbody.replaceChildren();
  status.textContent = assets.length ? '' : (keyword || publication ? '没有符合筛选条件的文案。' : '暂无文本素材。');
  const sig = [keyword, publication, document.getElementById('textAccount').value, document.getElementById('textFilterCategory').value, document.getElementById('textSort').value].join('|');
  const { rows } = pageSlice('text', assets, sig);
  textFiltered = assets;
  for (const asset of rows) {
      const row = tbody.insertRow();
      if (textJustAdded.has(asset.id)) row.className = 'just-added';
      const pick = document.createElement('input');
      pick.type = 'checkbox';
      pick.checked = textSel.has(asset.id);
      pick.onchange = () => { pick.checked ? textSel.add(asset.id) : textSel.delete(asset.id); updateTextSelUi(); };
      row.insertCell().append(pick);
      const content = row.insertCell();
      const inner = document.createElement('div');
      inner.className = 'clamp';
      inner.textContent = asset.content;
      inner.title = asset.content;
      content.style.minWidth = '260px';
      content.append(inner);
      const category = document.createElement('select');
      category.setAttribute('aria-label', '文案分类');
      category.style.cssText = 'padding:4px 6px;font-size:12.5px;max-width:130px;';
      fillTextCategoryOptions(category, '未分类', asset.category);
      category.onchange = () => changeTextAssetCategory(asset, category);
      row.insertCell().append(category);
      const nums = [asset.published + ' / ' + asset.analyzed, fmtNum(asset.views), fmtNum(asset.likes), fmtNum(asset.reposts), fmtNum(asset.replies), fmtNum(asset.bookmarks)];
      for (const value of nums) { const c = row.insertCell(); c.className = 'num'; c.textContent = value; }
      const last = row.insertCell();
      last.className = 'muted';
      last.style.whiteSpace = 'nowrap';
      last.textContent = asset.last_sent_at?.slice(0, 16).replace('T', ' ') || '—';
      const ops = row.insertCell();
      ops.style.whiteSpace = 'nowrap';
      const use = document.createElement('button');
      use.type = 'button';
      use.className = 'sec sm';
      use.textContent = '用此文案';
      use.onclick = () => {
        const editor = document.getElementById('mText');
        if (editor.value.trim() && editor.value !== asset.content && !confirm('替换编辑区当前文案？')) return;
        editor.value = asset.content;
        editor.dispatchEvent(new Event('input'));
        switchTab('manual');
        editor.focus();
      };
      const edit = document.createElement('button');
      edit.type = 'button';
      edit.className = 'ghost sm';
      edit.textContent = '编辑';
      edit.onclick = () => {
        const el = appendEditableDraft(asset.content, category.value, asset.id);
        el.scrollIntoView({ behavior: 'smooth', block: 'center' });
        el.focus();
      };
      const remove = document.createElement('button');
      remove.type = 'button';
      remove.className = 'del';
      remove.textContent = '删除';
      remove.onclick = () => deleteTextAsset(asset.id, remove);
      ops.append(use, ' ', edit, ' ', remove);
  }
  textPageIds = rows.map(a => a.id);
  updateTextSelUi();
  if (!document.getElementById('textReplacePanel').hidden) previewReplace();
}
let textSel = new Set();
let textJustAdded = new Set();
let textFiltered = [];
let textPageIds = [];
let rpPlan = [];
function updateTextSelUi() {
  const live = new Set((textAssetsCache || []).map(a => a.id));
  for (const id of [...textSel]) if (!live.has(id)) textSel.delete(id);
  document.getElementById('textSelCount').textContent = textSel.size;
  const pageBox = document.getElementById('textSelPage');
  pageBox.checked = textPageIds.length > 0 && textPageIds.every(id => textSel.has(id));
  pageBox.indeterminate = !pageBox.checked && textPageIds.some(id => textSel.has(id));
  fillTextCategoryOptions(document.getElementById('textBatchCategory'), '未分类');
}
function toggleTextPage(on) {
  for (const id of textPageIds) on ? textSel.add(id) : textSel.delete(id);
  renderTextAssets();
}
function selectAllFilteredText() { for (const a of textFiltered) textSel.add(a.id); renderTextAssets(); }
function clearTextSel() { textSel.clear(); renderTextAssets(); }
async function postJson(url, body) {
  const r = await fetch(url, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || '操作失败');
  return d;
}
async function batchSetTextCategory() {
  if (!textSel.size) return alert('请先勾选文案');
  const cat = document.getElementById('textBatchCategory').value;
  try {
    const d = await postJson('/api/text-assets/batch-category', { ids: [...textSel], category: cat });
    toast(`已把 ${d.updated} 条文案改到「${cat || '未分类'}」`, 'success');
    await loadTextCategories(); await loadTextAssets();
  } catch (e) { alert(e.message); }
}
async function batchDeleteText() {
  if (!textSel.size) return alert('请先勾选文案');
  if (!confirm(`从文案库删除已选的 ${textSel.size} 条文案？历史发帖和统计记录会保留。`)) return;
  try {
    const d = await postJson('/api/text-assets/batch-delete', { ids: [...textSel] });
    textSel.clear();
    toast(`已删除 ${d.deleted} 条文案`, 'success');
    await loadTextCategories(); await loadTextAssets();
  } catch (e) { alert(e.message); }
}
function toggleReplacePanel() {
  const panel = document.getElementById('textReplacePanel');
  panel.hidden = !panel.hidden;
  if (!panel.hidden) {
    document.querySelector(`input[name="rpScope"][value="${textSel.size ? 'sel' : 'filtered'}"]`).checked = true;
    document.getElementById('rpFind').focus();
    previewReplace();
  }
}
function rpPattern() {
  const find = document.getElementById('rpFind').value;
  if (!find) return null;
  const flags = 'g' + (document.getElementById('rpCase').checked ? '' : 'i');
  const src = document.getElementById('rpRegex').checked ? find : find.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  return new RegExp(src, flags);
}
function previewReplace() {
  const box = document.getElementById('rpPreview');
  const btn = document.getElementById('rpApply');
  rpPlan = [];
  btn.disabled = true;
  let re;
  try { re = rpPattern(); } catch (e) { box.innerHTML = `<div class="muted" style="color:var(--bad);">正则写法有误：${esc(e.message)}</div>`; return; }
  if (!re) { box.innerHTML = '<div class="muted">输入要查找的文字后，这里会预览哪些文案会被改。</div>'; return; }
  const scope = document.querySelector('input[name="rpScope"]:checked').value;
  const pool = scope === 'sel' ? (textAssetsCache || []).filter(a => textSel.has(a.id)) : textFiltered;
  const withText = document.getElementById('rpWith').value;
  const useRegex = document.getElementById('rpRegex').checked;
  const seen = new Map((textAssetsCache || []).map(a => [a.content, a.id]));
  for (const a of pool) {
    re.lastIndex = 0;
    if (!re.test(a.content)) continue;
    re.lastIndex = 0;
    const after = useRegex ? a.content.replace(re, withText) : a.content.replace(re, () => withText);
    if (after === a.content) continue;
    const clash = seen.has(after.trim()) && seen.get(after.trim()) !== a.id;
    re.lastIndex = 0;
    const one = new RegExp(re.source, re.flags.replace('g', ''));
    const marked = a.content.replace(re, m => '\u0001' + (useRegex ? m.replace(one, withText) : withText) + '\u0002');
    rpPlan.push({ id: a.id, before: a.content, after, marked, clash, empty: !after.trim() });
  }
  const ok = rpPlan.filter(x => !x.clash && !x.empty);
  const segs = (marked, tag) => marked.split(/(\u0001[\s\S]*?\u0002)/).map(part =>
    part.startsWith('\u0001') ? `<${tag}>${esc(part.slice(1, -1))}</${tag}>` : esc(part)).join('');
  const mark = s => { re.lastIndex = 0; return segs(s.replace(re, m => '\u0001' + m + '\u0002'), 'del'); };
  box.innerHTML = `<div style="margin-bottom:4px;">在${scope === 'sel' ? '已选的 ' + pool.length : '筛选出的 ' + pool.length} 条里，找到 <b>${rpPlan.length}</b> 条包含这段文字${rpPlan.length - ok.length ? `，其中 ${rpPlan.length - ok.length} 条不能替换（替换后为空或与已有文案重复）` : ''}。</div>` +
    rpPlan.slice(0, 100).map(x => `<div class="rp-item"><div>${mark(x.before)}</div><div>${x.empty ? '<span class="muted">（替换后为空）</span>' : segs(x.marked, 'ins')}</div>${x.clash ? '<div class="err">替换后会和另一条已有文案完全一样，这条会跳过</div>' : ''}</div>`).join('') +
    (rpPlan.length > 100 ? `<div class="muted" style="padding-top:6px;">只显示前 100 条，替换时会处理全部 ${rpPlan.length} 条。</div>` : '');
  btn.disabled = !ok.length;
  btn.textContent = ok.length ? `替换 ${ok.length} 条` : '替换';
}
async function applyReplace() {
  const ok = rpPlan.filter(x => !x.clash && !x.empty);
  if (!ok.length) return;
  if (!confirm(`确认替换 ${ok.length} 条文案？旧版本会保留在历史里，统计数据不受影响。`)) return;
  const btn = document.getElementById('rpApply'); btn.disabled = true;
  try {
    const d = await postJson('/api/text-assets/batch-update', { items: ok.map(x => ({ id: x.id, content: x.after })) });
    toast(`已替换 ${d.updated} 条${d.errors.length ? `，${d.errors.length} 条失败` : ''}`, d.errors.length ? 'error' : 'success');
    if (d.errors.length) alert('以下文案没有替换：\n' + d.errors.map(e => `#${e.id}：${e.error}`).join('\n'));
    await loadTextAssets();
  } catch (e) { alert(e.message); btn.disabled = false; }
}
async function deleteTextAsset(id, button) {
  if (!confirm('从素材库删除这条文案？历史发帖和统计记录会保留。')) return;
  button.disabled = true;
  try {
    const response = await fetch('/api/text-assets/' + id, { method: 'DELETE' });
    if (!response.ok) {
      const result = await response.json();
      throw new Error(result.detail || '删除文案失败。');
    }
    await loadTextAssets();
  } catch (error) {
    document.getElementById('textAssetStatus').textContent = error.message || '删除文案失败。';
  } finally {
    button.disabled = false;
  }
}
async function changeTextAssetCategory(asset, select) {
  const body = new FormData();
  body.set('category', select.value);
  select.disabled = true;
  try {
    const response = await fetch('/api/text-assets/' + asset.id + '/category', { method: 'PUT', body });
    if (!response.ok) throw new Error();
    await loadTextAssets();
  } catch {
    select.value = asset.category;
    document.getElementById('textAssetStatus').textContent = '分类保存失败，请重试。';
  } finally {
    select.disabled = false;
  }
}
function fillTextCategoryOptions(select, emptyLabel, selected = select.value) {
  select.replaceChildren(new Option(emptyLabel, ''), ...textCategories.map(c => new Option(c.name, c.name)));
  select.value = textCategories.some(c => c.name === selected) ? selected : '';
}
async function submitTextAsset(content, category, assetId = null) {
  const body = new FormData();
  body.set('content', content);
  body.set('category', category);
  const url = assetId === null ? '/api/text-assets' : '/api/text-assets/' + assetId;
  const response = await fetch(url, { method: assetId === null ? 'POST' : 'PUT', body });
  if (!response.ok) {
    const result = await response.json();
    throw new Error(typeof result.detail === 'string' ? result.detail : '保存文案失败。');
  }
  try { return (await response.json()).id; } catch { return null; }
}
async function addTextAsset(event) {
  event.preventDefault();
  const form = event.currentTarget;
  const editor = form.elements.content;
  const status = document.getElementById('textAssetStatus');
  const button = form.querySelector('button');
  if (!editor.value.trim()) { status.textContent = '请输入文案。'; return; }
  button.disabled = true;
  try {
    await submitTextAsset(editor.value, form.elements.category.value);
    editor.value = '';
    await loadTextAssets();
  } catch (error) {
    status.textContent = error.message || '保存文案失败，请重试。';
  } finally {
    button.disabled = false;
  }
}
async function saveCurrentText() {
  const content = document.getElementById('mText').value;
  const status = document.getElementById('mStatus');
  if (!content.trim()) { status.textContent = '请输入文案。'; return; }
  try {
    await submitTextAsset(content, document.getElementById('mGroup').value);
    status.textContent = '已保存到文本素材库。';
  } catch (error) {
    status.textContent = error.message || '保存文案失败。';
  }
}
async function loadWeeklyOptions() {
  const status = document.getElementById('weeklyStatus');
  try {
    await Promise.all([loadAccounts(), loadQueueGroups()]);
    for (const [id, values] of [
      ['weeklyAccount', accountsList],
      ['weeklyGroup', queueGroups.map(group => group.name)]
    ]) {
      const select = document.getElementById(id);
      const previous = select.value;
      select.replaceChildren(...values.map(value => new Option(value, value)));
      if (values.includes(previous)) select.value = previous;
    }
    await loadWeeklySlots();
  } catch {
    status.textContent = '无法加载周日历选项，请重新打开此标签页。';
  }
}
function resetWeeklyForm() {
  editingWeeklySlot = null;
  document.getElementById('weeklySave').textContent = '添加时段';
  document.getElementById('weeklyCancel').hidden = true;
}
async function loadWeeklySlots() {
  const accountSelect = document.getElementById('weeklyAccount');
  const account = accountSelect.value;
  const grid = document.getElementById('weeklyGrid');
  const status = document.getElementById('weeklyStatus');
  grid.replaceChildren();
  status.textContent = account ? '' : '请先添加一个账号。';
  if (!account) return;
  try {
    const response = await fetch('/api/weekly-slots?' + new URLSearchParams({ account }));
    if (!response.ok) throw new Error();
    const slots = await response.json();
    if (accountSelect.value !== account) return;
    const days = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
    grid.replaceChildren(...days.map((day, weekday) => {
      const column = document.createElement('section');
      column.className = 'card';
      column.style.padding = '10px';
      const heading = document.createElement('strong');
      heading.textContent = day;
      column.append(heading);
      for (const slot of slots.filter(item => item.weekday === weekday)) {
        const entry = document.createElement('div');
        entry.style.marginTop = '10px';
        const title = document.createElement('div');
        title.textContent = slot.posting_time + ' · ' + slot.queue_group;
        const label = document.createElement('div');
        label.className = 'muted';
        label.textContent = '待取 ' + slot.waiting + ' 条';
        const edit = document.createElement('button');
        edit.type = 'button';
        edit.className = 'sec';
        edit.textContent = '编辑';
        edit.onclick = () => {
          editingWeeklySlot = slot.id;
          document.getElementById('weeklyDay').value = slot.weekday;
          document.getElementById('weeklyTime').value = slot.posting_time;
          document.getElementById('weeklyGroup').value = slot.queue_group;
          document.getElementById('weeklySave').textContent = '保存修改';
          document.getElementById('weeklyCancel').hidden = false;
        };
        const remove = document.createElement('button');
        remove.type = 'button';
        remove.className = 'del';
        remove.textContent = '删除';
        remove.onclick = async () => {
          if (!confirm('删除这个每周时段？')) return;
          if (await weeklyRequest('/api/weekly-slots/' + slot.id, { method: 'DELETE' })) {
            if (editingWeeklySlot === slot.id) resetWeeklyForm();
            await loadWeeklySlots();
          }
        };
        entry.append(title, label, edit, remove);
        column.append(entry);
      }
      return column;
    }));
  } catch {
    if (accountSelect.value === account) status.textContent = '无法加载周排期。';
  }
}
async function weeklyRequest(url, options) {
  const status = document.getElementById('weeklyStatus');
  try {
    const response = await fetch(url, options);
    if (response.ok) return true;
    const error = await response.json();
    status.textContent = typeof error.detail === 'string' ? error.detail : '请检查排期填写内容。';
  } catch {
    status.textContent = '周排期保存失败，请重试。';
  }
  return false;
}
async function saveWeeklySlot(event) {
  event.preventDefault();
  const body = new FormData(event.currentTarget);
  if (editingWeeklySlot !== null) body.set('slot_id', editingWeeklySlot);
  const button = document.getElementById('weeklySave');
  button.disabled = true;
  try {
    if (await weeklyRequest('/api/weekly-slots', { method: 'POST', body })) {
      resetWeeklyForm();
      await loadWeeklySlots();
    }
  } finally {
    button.disabled = false;
  }
}
function updateWeeklyInputMode() {
  const weekly = document.getElementById('mWeekly').checked;
  for (const id of ['mStart', 'mInterval', 'mJitterMins']) {
    document.getElementById(id).disabled = weekly;
  }
  for (const input of document.querySelectorAll('#batchBody input[type="datetime-local"]')) {
    input.disabled = weekly;
  }
}
function fmtLocal(d) {
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth()+1)}-${pad(d.getDate())}T${pad(d.getHours())}:${pad(d.getMinutes())}`;
}
function setDefaultTime() {
  if (!document.getElementById('mStart').value) {
    document.getElementById('mStart').value = fmtLocal(new Date(Date.now() + 10 * 60000));
  }
  if (!document.getElementById('watchNextRun').value) {
    document.getElementById('watchNextRun').value = fmtLocal(new Date(Date.now() + 15 * 60000));
  }
}
const UNIT_LABELS = { minutes: '分钟', hours: '小时', days: '天', weeks: '周', months: '月' };
function calcTime(idx) {
  const startVal = document.getElementById('mStart').value;
  const base = startVal ? new Date(startVal) : new Date(Date.now() + 10 * 60000);
  const val = parseFloat(document.getElementById('mInterval').value || '60');
  const unit = document.getElementById('mIntervalUnit').value || 'minutes';
  if (unit === 'months') {
    const d = new Date(base.getTime());
    const origDay = d.getDate();
    d.setDate(1);
    d.setMonth(d.getMonth() + idx * Math.round(val));
    const maxDay = new Date(d.getFullYear(), d.getMonth() + 1, 0).getDate();
    d.setDate(Math.min(origDay, maxDay));
    return fmtLocal(d);
  }
  const mult = { minutes: 60000, hours: 3600000, days: 86400000, weeks: 604800000 }[unit] || 60000;
  return fmtLocal(new Date(base.getTime() + idx * val * mult));
}
function openNasModal(mode, start = '') {
  nasMode = mode;
  nasSelected.clear();
  document.getElementById('nasMkdirBtn').hidden = mode !== 'longdir';
  updateNasCount();
  document.getElementById('nasModal').style.display = 'flex';
  loadNasDir(start);
}
async function nasMkdir() {
  const name = prompt(`在 /${nasCurrent || ''} 下新建文件夹，名称：`, '超长视频')?.trim();
  if (!name) return;
  try {
    const d = await postJson('/api/nas-mkdir', { parent: nasCurrent, name });
    await loadNasDir(d.rel_path);
  } catch (e) { alert(e.message); }
}
function closeNasModal() {
  document.getElementById('nasModal').style.display = 'none';
}
function updateNasCount() {
  if (nasMode === 'longdir') {
    document.getElementById('nasSelCount').innerText = nasCurrent ? `超长视频将移到：/${nasCurrent}/` : '请进入或新建一个文件夹';
  } else if (nasMode === 'folder') {
    document.getElementById('nasSelCount').innerText = nasCurrent ? `当前文件夹: /${nasCurrent}` : '请进入要监听的文件夹';
  } else {
    document.getElementById('nasSelCount').innerText = nasSelected.size ? `已选 ${nasSelected.size} 个文件` : '未选择文件';
  }
}
async function loadNasDir(subpath) {
  const r = await fetch(`/api/nas-media?subpath=${encodeURIComponent(subpath)}`);
  if (!r.ok) { alert('读取 NAS 目录失败'); return; }
  const data = await r.json();
  nasCurrent = data.current;
  nasParent = data.parent;
  document.getElementById('nasCurPath').innerText = '/' + data.current;
  updateNasCount();
  const box = document.getElementById('nasList');
  let html = '';
  data.dirs.forEach(d => {
    html += `<div class="nas-item" data-path="${esc(d.rel_path)}" onclick="loadNasDir(this.dataset.path)">
      <span>📁 ${esc(d.name)}</span><span class="muted">进入 &gt;</span>
    </div>`;
  });
  const isFolderPick = (nasMode === 'folder' || nasMode === 'longdir');
  if (isFolderPick && data.files.length) {
    html += `<div class="muted" style="padding:8px 12px;background:#f8fafc;border-bottom:1px solid #f1f5f9;font-size:12.5px;">当前目录共有 ${data.files.length} 个媒体文件（可点击缩略图或「预览」查看）</div>`;
  }
  data.files.forEach(f => {
    const checked = nasSelected.has(f.rel_path) ? 'checked' : '';
    const mediaAttrs = `data-path="${esc(f.rel_path)}" data-name="${esc(f.name)}"`;
    const thumbUrl = '/api/nas-media/thumb?subpath=' + encodeURIComponent(f.rel_path);
    const thumbHtml = `<div class="thumb nas-thumb" ${mediaAttrs} onclick="event.preventDefault();event.stopPropagation();openNasMediaPreview(this.dataset.path, this.dataset.name)" title="点击预览 / 播放">${f.is_video ? '<span class="play">▶</span>' : ''}<img loading="lazy" src="${thumbUrl}" alt="" onerror="this.parentElement.classList.add('none');this.remove();"></div>`;
    if (!isFolderPick) {
      html += `<div class="nas-file-row">
        <label class="nas-file-main">
          <input type="checkbox" name="nasPick" ${checked} ${mediaAttrs} onchange="toggleNasFile(this.dataset.path, this.dataset.name, ${f.size_mb}, this.checked)">
          ${thumbHtml}
          <span class="nas-file-name" title="${esc(f.name)}">${esc(f.name)}</span>
        </label>
        <div style="display:flex;align-items:center;gap:8px;flex:none;">
          <span class="muted" style="font-size:12px;">${f.size_mb} MB</span>
          <button type="button" class="sec sm" ${mediaAttrs} onclick="openNasMediaPreview(this.dataset.path, this.dataset.name)">预览</button>
        </div>
      </div>`;
    } else {
      html += `<div class="nas-file-row">
        <div class="nas-file-main" ${mediaAttrs} onclick="openNasMediaPreview(this.dataset.path, this.dataset.name)">
          ${thumbHtml}
          <span class="nas-file-name" title="${esc(f.name)}">${esc(f.name)}</span>
        </div>
        <div style="display:flex;align-items:center;gap:8px;flex:none;">
          <span class="muted" style="font-size:12px;">${f.size_mb} MB</span>
          <button type="button" class="sec sm" ${mediaAttrs} onclick="openNasMediaPreview(this.dataset.path, this.dataset.name)">预览</button>
        </div>
      </div>`;
    }
  });
  if (!html) html = '<div class="muted" style="padding:16px;">该目录下没有子文件夹或图片/视频文件</div>';
  box.innerHTML = html;
}
function toggleNasFile(relPath, name, sizeMb, checked) {
  if (checked) nasSelected.set(relPath, { rel_path: relPath, name, size_mb: sizeMb });
  else nasSelected.delete(relPath);
  updateNasCount();
}
function confirmNasSelect() {
  if (nasMode === 'content') {
    if (nasSelected.size !== 1) { alert('请选择一个素材文件'); return; }
    contentSetMedia(contentPickerIndex, nasSelected.keys().next().value);
    closeNasModal();
    return;
  }
  if (nasMode === 'longdir') {
    if (!nasCurrent) { alert('请选择媒体根目录下的子文件夹'); return; }
    document.getElementById('msLongDir').value = nasCurrent;
    closeNasModal();
    saveMediaSettings();
    return;
  }
  if (nasMode === 'folder') {
    if (!nasCurrent) { alert('请进入一个具体的子文件夹'); return; }
    document.getElementById('watchFolder').value = nasCurrent;
    closeNasModal();
    return;
  }
  if (!nasSelected.size) { alert('请至少选择一个文件'); return; }
  const acc = document.getElementById('mAccount').value || (accountsList[0] || 'default');
  Array.from(nasSelected.values()).forEach(item => {
    batchItems.push({ account: acc, file: null, nasItem: item, content: '', scheduledAt: calcTime(batchItems.length) });
  });
  renderBatch();
  closeNasModal();
}
let watchRulesCache = [];
let editingWatchId = null;

async function loadWatchRules() {
  const rows = await fetch('/api/watch-rules').then(x => x.json());
  watchRulesCache = rows;
  const tb = document.getElementById('watchTableBody');
  if (!rows.length) {
    tb.innerHTML = '<tr><td colspan="6" class="empty">还没有自动取料规则，在下方新建一条。</td></tr>';
    return;
  }
  tb.innerHTML = rows.map(r => `
    <tr>
      <td>${accBadgeHtml(r.account)}<div class="muted" style="margin-top:3px;">${esc(r.queue_group || '默认队列')}</div></td>
      <td style="min-width:200px;"><code class="path">/${esc(r.nas_folder).replaceAll('/', '/<wbr>')}</code>${r.caption_category ? `<div class="muted" style="margin-top:3px;">文案分类：${esc(r.caption_category)}</div>` : ''}${r.delete_after_hours > 0 ? `<div class="muted">发后 ${r.delete_after_hours}h 内随机删</div>` : ''}</td>
      <td style="white-space:nowrap;">${r.schedule_mode === 'slots' ? `每天 ${esc(r.time_slots || '-')}` : `每 ${r.interval_value || r.interval_hours} ${UNIT_LABELS[r.interval_unit || "minutes"] || "分钟"}<div class="muted">${activeText(r.active_start, r.active_end)}</div>`}<div class="muted">下次 ${relDay(r.next_run_at)}</div></td>
      <td style="white-space:nowrap;">${r.stock && r.stock.remaining != null ? `<div>${stockText(r.stock)}</div>` : ''}已用 ${r.used_count}${r.too_long_count ? ` · <span style="color:var(--warn);">超长 ${r.too_long_count}</span>` : ''}<div class="muted"><a href="javascript:void(0)" onclick="showFps('${esc(r.account)}')">查看</a> · <a href="javascript:void(0)" onclick="clearFps('${esc(r.account)}')">重置</a></div></td>
      <td style="min-width:180px;">
        ${r.enabled && r.ai && r.ai.active ? modeBadge(r.ai, r.account) : `<span class="badge ${r.enabled ? 'ok' : 'gray'}"><span class="dot"></span>${r.enabled ? '运行中' : '已暂停'}</span>`}
        ${r.last_note ? `<div class="muted" style="margin-top:4px;word-break:break-all;">${esc(r.last_note)}</div>` : ''}
      </td>
      <td><div class="row-actions">
        <button type="button" class="sec sm" onclick="openWatchPreview(${r.id})">预览下一条</button>
        <button type="button" class="sec sm" onclick="runWatchNow(${r.id})">立即取 1 条</button>
        <span class="links">
          <button type="button" class="ghost sm" onclick="editWatchRule(${r.id})">编辑</button>
          <button type="button" class="ghost sm" onclick="toggleWatch(${r.id})">${r.enabled ? '暂停' : '启用'}</button>
          <button type="button" class="ghost sm" style="color:var(--bad);" onclick="delWatch(${r.id})">删除</button>
        </span>
      </div></td>
    </tr>`).join('');
  if (currentTab === 'overview') renderOverview();
}
function toggleWatchMode() {
  if (typeof updateActiveInfo === 'function') updateActiveInfo();
  const m = document.getElementById('watchMode').value;
  document.getElementById('watchIntervalBox').style.display = m === 'interval' ? 'contents' : 'none';
  document.getElementById('watchSlotsBox').style.display = m === 'slots' ? 'contents' : 'none';
}
function updateWatchCaptionSource() {
  document.getElementById('watchCaption').disabled = !!document.getElementById('watchCaptionCategory').value;
}
function editWatchRule(id) {
  const r = watchRulesCache.find(x => x.id === id);
  if (!r) return;
  editingWatchId = id;
  document.getElementById('watchAccount').value = r.account;
  document.getElementById('watchFolder').value = r.nas_folder;
  document.getElementById('watchCaption').value = r.caption_template || '';
  document.getElementById('watchCaptionCategory').value = r.caption_category || '';
  updateWatchCaptionSource();
  document.getElementById('watchInterval').value = r.interval_value || r.interval_hours;
  document.getElementById('watchIntervalUnit').value = r.interval_unit || 'minutes';
  document.getElementById('watchNextRun').value = r.next_run_at.slice(0, 16);
  document.getElementById('watchJitterMins').value = r.jitter || 0;
  document.getElementById('watchDelHrs').value = r.delete_after_hours || 0;
  document.getElementById('watchDelJitterMins').value = (r.del_jitter_minutes !== undefined && r.del_jitter_minutes !== null) ? r.del_jitter_minutes : 30;
  document.getElementById('watchMode').value = r.schedule_mode || 'interval';
  document.getElementById('watchSlots').value = r.time_slots || '';
  document.getElementById('watchGroup').value = r.queue_group || '默认队列';
  toggleWatchMode();
  document.getElementById('watchSubmitBtn').innerText = '保存修改';
  document.getElementById('watchCancelBtn').style.display = 'inline-block';
  document.getElementById('watchFormTitle').textContent = '编辑规则 · ' + r.account;
  document.getElementById('watchFormCard').scrollIntoView({ behavior: 'smooth' });
}
function cancelEditWatch() {
  editingWatchId = null;
  document.getElementById('watchFolder').value = '';
  document.getElementById('watchCaption').value = '';
  document.getElementById('watchCaptionCategory').value = '';
  updateWatchCaptionSource();
  document.getElementById('watchInterval').value = '60';
  document.getElementById('watchIntervalUnit').value = 'minutes';
  document.getElementById('watchDelHrs').value = '0';
  document.getElementById('watchJitterMins').value = '3';
  document.getElementById('watchDelJitterMins').value = '30';
  document.getElementById('watchMode').value = 'interval';
  document.getElementById('watchSlots').value = '';
  toggleWatchMode();
  document.getElementById('watchSubmitBtn').innerText = '添加自动取料规则';
  document.getElementById('watchFormTitle').textContent = '新建自动取料规则';
  document.getElementById('watchCancelBtn').style.display = 'none';
}
async function createWatchRule(e) {
  e.preventDefault();
  const fd = new FormData();
  fd.append('account', document.getElementById('watchAccount').value);
  fd.append('nas_folder', document.getElementById('watchFolder').value);
  fd.append('caption_template', document.getElementById('watchCaption').value);
  const captionCategory = document.getElementById('watchCaptionCategory').value;
  fd.append('caption_category', captionCategory);
  fd.append('use_caption_template', !captionCategory);
  fd.append('interval_hours', document.getElementById('watchInterval').value);
  fd.append('interval_unit', document.getElementById('watchIntervalUnit').value || 'minutes');
  fd.append('next_run_at', document.getElementById('watchNextRun').value);
  fd.append('jitter_minutes', document.getElementById('watchJitterMins').value || '0');
  fd.append('delete_after_hours', document.getElementById('watchDelHrs').value || '0');
  fd.append('del_jitter_minutes', document.getElementById('watchDelJitterMins').value || '0');
  fd.append('schedule_mode', document.getElementById('watchMode').value);
  fd.append('time_slots', document.getElementById('watchSlots').value || '');
  fd.append('queue_group', document.getElementById('watchGroup').value || '默认队列');
  const url = editingWatchId ? `/api/watch-rules/${editingWatchId}` : '/api/watch-rules';
  const method = editingWatchId ? 'PUT' : 'POST';
  const r = await fetch(url, { method, body: fd });
  if (r.ok) {
    toast(editingWatchId ? '规则已更新' : '规则已添加', 'success');
    cancelEditWatch();
    loadWatchRules();
  } else {
    const err = await r.json();
    alert(err.detail || '保存失败');
  }
}
async function runWatchNow(id) {
  await fetch(`/api/watch-rules/${id}/run-now`, { method: 'POST' });
  setTimeout(() => { loadWatchRules(); loadPosts(); }, 2500);
}
let wpState = { ruleId: null, offset: 0, enabled: false, candidate: null, hasNext: false };
async function openWatchPreview(ruleId, offset = 0) {
  wpState.ruleId = ruleId;
  wpState.offset = Math.max(0, offset);
  wpState.candidate = null;
  document.getElementById('watchPreviewModal').style.display = 'flex';
  document.getElementById('wpBody').innerHTML = '<div class="muted" style="padding:28px;text-align:center;">正在检索下一条可用素材…</div>';
  document.getElementById('wpCaptionWrap').hidden = true;
  document.getElementById('wpPrevBtn').hidden = true;
  document.getElementById('wpNextBtn').hidden = true;
  document.getElementById('wpSendBtn').hidden = true;
  document.getElementById('wpPauseBtn').hidden = true;
  document.getElementById('wpRunningHint').hidden = true;
  try {
    const r = await fetch(`/api/watch-rules/${ruleId}/preview-next?offset=${wpState.offset}`);
    const d = await r.json();
    if (!r.ok) {
      document.getElementById('wpBody').innerHTML = `<div class="muted" style="padding:24px;text-align:center;color:var(--bad);">${esc(d.detail || '加载失败')}</div>`;
      return;
    }
    wpState.enabled = !!d.enabled;
    wpState.candidate = d.candidate;
    wpState.hasNext = !!d.has_next;
    document.getElementById('wpAccountBadge').innerHTML = accBadgeHtml(d.account);
    document.getElementById('wpStatusBadge').innerHTML = d.enabled
      ? '<span class="badge ok"><span class="dot"></span>运行中</span>'
      : '<span class="badge gray"><span class="dot"></span>已暂停</span>';
    document.getElementById('wpIndexLabel').textContent = d.candidate ? `第 ${wpState.offset + 1} 个候选` : '';
    const prevBtn = document.getElementById('wpPrevBtn');
    const nextBtn = document.getElementById('wpNextBtn');
    const sendBtn = document.getElementById('wpSendBtn');
    const pauseBtn = document.getElementById('wpPauseBtn');
    const runHint = document.getElementById('wpRunningHint');
    prevBtn.hidden = wpState.offset <= 0;
    nextBtn.hidden = !d.candidate;
    nextBtn.disabled = !d.has_next;
    nextBtn.textContent = d.has_next ? '看下一个 →' : '没有更多了';
    if (!d.candidate) {
      document.getElementById('wpBody').innerHTML = '<div class="muted" style="padding:28px;text-align:center;">该监听目录暂时没有更多可用新素材。</div>';
      return;
    }
    const c = d.candidate;
    const url = '/api/nas-media/file?subpath=' + encodeURIComponent(c.rel_path);
    const durTxt = c.duration_sec != null ? ` · 时长 ${Math.floor(c.duration_sec/60)}:${String(Math.floor(c.duration_sec%60)).padStart(2,'0')}` : '';
    const mediaHtml = c.is_video
      ? `<video src="${url}" controls playsinline style="max-width:100%;max-height:46vh;border-radius:8px;background:#000;"></video>`
      : `<img src="${url}" style="max-width:100%;max-height:46vh;border-radius:8px;">`;
    document.getElementById('wpBody').innerHTML = `
      <div style="text-align:center;background:#0f172a0a;border-radius:10px;padding:10px;">${mediaHtml}</div>
      <div class="muted" style="margin-top:8px;font-size:12.5px;word-break:break-all;">
        <b>${esc(c.file_name)}</b> · ${c.size_mb} MB${durTxt} · 指纹 <code>${esc(c.sha256.slice(0, 10))}</code><br>
        路径：<code>/${esc(c.rel_path)}</code>
      </div>`;
    const capWrap = document.getElementById('wpCaptionWrap');
    const capEl = document.getElementById('wpCaption');
    capWrap.hidden = false;
    capEl.value = c.caption || '';
    capEl.readOnly = d.enabled;
    document.getElementById('wpCaptionHint').textContent = d.enabled
      ? (c.cooldown_note ? `（${c.cooldown_note}）` : '（只读预览）')
      : `（发送前可直接修改${c.cooldown_note ? ' · ' + c.cooldown_note : ''}）`;
    if (d.enabled) {
      runHint.hidden = false;
      pauseBtn.hidden = false;
      sendBtn.hidden = true;
    } else {
      runHint.hidden = true;
      pauseBtn.hidden = true;
      sendBtn.hidden = false;
      sendBtn.disabled = false;
      sendBtn.textContent = '发送这一条';
    }
  } catch (e) {
    document.getElementById('wpBody').innerHTML = '<div class="muted" style="padding:24px;text-align:center;color:var(--bad);">加载失败，请重试</div>';
  }
}
function closeWatchPreview() {
  document.getElementById('wpBody').innerHTML = '';
  document.getElementById('watchPreviewModal').style.display = 'none';
}
function stepWatchPreview(delta) {
  if (!wpState.ruleId) return;
  openWatchPreview(wpState.ruleId, Math.max(0, wpState.offset + delta));
}
async function pauseAndKeepPreview() {
  if (!wpState.ruleId) return;
  await fetch(`/api/watch-rules/${wpState.ruleId}/toggle`, { method: 'POST' });
  toast('已暂停该自动取料规则', 'success');
  loadWatchRules();
  openWatchPreview(wpState.ruleId, wpState.offset);
}
async function sendWatchCandidate() {
  if (!wpState.ruleId || !wpState.candidate) return;
  const btn = document.getElementById('wpSendBtn');
  btn.disabled = true;
  btn.textContent = '发送中…';
  try {
    const r = await fetch(`/api/watch-rules/${wpState.ruleId}/send-candidate`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        rel_path: wpState.candidate.rel_path,
        caption: document.getElementById('wpCaption').value,
      }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) {
      toast(d.detail || '发送失败', 'error');
      btn.disabled = false;
      btn.textContent = '发送这一条';
      return;
    }
    toast(`已加入发送：${d.file_name}`, 'success');
    loadWatchRules();
    loadPosts();
    openWatchPreview(wpState.ruleId, wpState.offset);
  } catch (e) {
    toast('发送失败', 'error');
    btn.disabled = false;
    btn.textContent = '发送这一条';
  }
}
async function toggleWatch(id) {
  await fetch(`/api/watch-rules/${id}/toggle`, { method: 'POST' });
  loadWatchRules();
}
async function delWatch(id) {
  await fetch(`/api/watch-rules/${id}`, { method: 'DELETE' });
  loadWatchRules();
}
async function showFps(acc) {
  const rows = await fetch(`/api/fingerprints/${acc}`).then(x => x.json());
  if (!rows.length) { alert(`账号 [${acc}] 暂无指纹记录`); return; }
  const lines = rows.slice(0, 30).map(r => {
    const dur = r.duration_sec ? ` (${Math.floor(r.duration_sec/60)}:${String(Math.floor(r.duration_sec%60)).padStart(2,'0')})` : '';
    const tag = r.status === 'too_long' ? '[超长跳过]' : '[已用]';
    return `${tag} ${r.file_name}${dur}  #${r.sha256.slice(0,8)}`;
  });
  alert(`账号 [${acc}] 最近指纹记录（共 ${rows.length} 条）：\n\n` + lines.join('\n'));
}
async function clearFps(acc) {
  if (!confirm(`确定清空账号 [${acc}] 的已发文件指纹记录吗？`)) return;
  await fetch(`/api/fingerprints/${acc}`, { method: 'DELETE' });
  loadWatchRules();
}
let activeAccTagFilter = '';
let activeLiveTagFilter = '';
function renderAccountTagsCell(key, tags) {
  const list = Array.isArray(tags) ? tags : [];
  const chips = list.map(t => `<span class="acct-tag-chip">#${esc(t)}</span>`).join('');
  const btnText = list.length ? '编辑' : '+ 标签';
  const safeKey = esc(key).replace(/'/g, "\\'");
  const safeCur = esc(list.join(', ')).replace(/'/g, "\\'");
  return `<div class="acct-tags">${chips}<button type="button" class="acct-tag-add" onclick="editAccountTags('${safeKey}', '${safeCur}')">${btnText}</button></div>`;
}
async function editAccountTags(key, currentStr) {
  const input = prompt(`为账号 [${key}] 设置标签（多个标签用逗号分隔，留空则清除）：`, currentStr || '');
  if (input === null) return;
  try {
    const r = await fetch(`/api/accounts/${encodeURIComponent(key)}/tags`, {
      method: 'PUT',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ tags: input }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) { toast(d.detail || '保存标签失败', 'error'); return; }
    toast(d.tags && d.tags.length ? `已更新标签：${d.tags.join('、')}` : '已清空标签', 'success');
    await loadAccounts();
    if (key.startsWith('tg:')) await tgLoadSettings();
    if (accLiveData) loadAccountsLive(false);
  } catch (e) {
    toast('保存标签失败', 'error');
  }
}
function renderAccTagFilterBar() {
  const bar = document.getElementById('accTagFilterBar');
  const tb = document.getElementById('accTableBody');
  if (!bar || !tb) return;
  const counts = {};
  Object.values(accountsMeta || {}).forEach(a => (a.tags || []).forEach(t => { counts[t] = (counts[t] || 0) + 1; }));
  if (tgCfg && Array.isArray(tgCfg.chats)) {
    tgCfg.chats.forEach(c => (c.tags || []).forEach(t => { counts[t] = (counts[t] || 0) + 1; }));
  }
  const tags = Object.keys(counts).sort((a, b) => a.localeCompare(b, 'zh-CN'));
  if (activeAccTagFilter && !counts[activeAccTagFilter]) activeAccTagFilter = '';
  if (!tags.length) {
    bar.hidden = true;
    bar.innerHTML = '';
  } else {
    bar.hidden = false;
    bar.innerHTML = `<span class="muted" style="font-size:12px;">按标签筛选：</span>` +
      `<button type="button" class="tag-pill ${!activeAccTagFilter ? 'active' : ''}" onclick="setAccTagFilter('')">全部</button>` +
      tags.map(t => {
        const st = esc(t).replace(/'/g, "\\'");
        return `<button type="button" class="tag-pill ${activeAccTagFilter === t ? 'active' : ''}" onclick="setAccTagFilter('${st}')">#${esc(t)} <span style="opacity:.75;">${counts[t]}</span></button>`;
      }).join('');
  }
  tb.querySelectorAll('tr[data-acc-tags]').forEach(tr => {
    if (!activeAccTagFilter) { tr.hidden = false; return; }
    const rowTags = (tr.getAttribute('data-acc-tags') || '').split('\u001f').filter(Boolean);
    tr.hidden = !rowTags.includes(activeAccTagFilter);
  });
}
function setAccTagFilter(tag) {
  activeAccTagFilter = tag || '';
  renderAccTagFilterBar();
}
function setLiveTagFilter(tag) {
  activeLiveTagFilter = tag || '';
  renderAccountsLive();
}
async function loadAccounts() {
  const res = await fetch('/api/accounts').then(x => x.json());
  accountsList = res.map(a => a.name);
  accountsMeta = Object.fromEntries(res.map(a => [a.name, a]));
  if (currentTab === 'account-mgr') loadAnalysisSources();
  const tb = document.getElementById('accTableBody');
  if (!res.length) {
    tb.innerHTML = '<tr><td colspan="8" class="empty">暂无发布账号，请先选择上方的连接方式。</td></tr>';
  } else {
    tb.innerHTML = res.map(a => `
      <tr data-acc-tags="${esc((a.tags || []).join('\u001f'))}">
        <td><a class="acc-link" href="${esc(accProfileUrl(a))}" target="_blank" rel="noopener" title="打开账号主页">${accAvatarHtml(a.avatar, a.name)}<span style="display:inline-flex;flex-direction:column;min-width:0;"><span>${accBadgeHtml(a.name, false)}</span>${a.display_name && a.display_name.toLowerCase() !== a.name.toLowerCase() ? `<span class="muted" style="font-size:12px;margin-top:2px;line-height:1.2;">${esc(a.display_name)}</span>` : ''}</span></a></td>
        <td>${renderAccountTagsCell(a.name, a.tags)}</td>
        <td>${a.platform === 'bsky' ? `<span class="badge ok"><span class="dot"></span>Bluesky 直连</span> <span class="muted">@${esc(a.bsky_handle)}</span> <select onchange="updateBskyLabel('${esc(a.name)}', this.value)" style="padding:2px 6px;font-size:12px;margin-left:4px;"><option value="sexual" ${a.bsky_self_label==='sexual'?'selected':''}>sexual</option><option value="porn" ${a.bsky_self_label==='porn'?'selected':''}>porn</option><option value="nudity" ${a.bsky_self_label==='nudity'?'selected':''}>nudity</option><option value="" ${!a.bsky_self_label?'selected':''}>无标签</option></select>` : (a.buffer_channel_id ? `<span class="badge ok"><span class="dot"></span>${esc(a.buffer_account ? 'Buffer · ' + a.buffer_account : 'Buffer')}</span> <span class="muted">${esc(a.buffer_channel_id)}</span>` : '<span class="badge warn">未绑定 Buffer</span>')}</td>
        <td>${accActiveCell(a.name)}</td>
        <td class="num">${a.pending}</td>
        <td class="num">${a.sent}</td>
        <td class="muted" style="white-space:nowrap;">${fmtDt(a.updated_at)}</td>
        <td style="white-space:nowrap;text-align:right;">
          <button type="button" class="sec sm" style="margin-right:4px;" onclick="renameAccount('${esc(a.name)}')">改名</button>
          <button type="button" class="del" onclick="delAccount('${esc(a.name)}')">移除</button>
        </td>
      </tr>`).join('');
  }
  const opts = accountsList.length
    ? accountsList.map(n => `<option value="${n}">${esc(accLabel(n))}</option>`).join('')
    : '<option value="">请先添加账号</option>';
  const hAccSel = document.getElementById('histFilterAcc');
  if (hAccSel) {
    const curH = hAccSel.value;
    hAccSel.innerHTML = '<option value="">全部账号</option>' + accountsList.map(n => `<option value="${n}">${esc(accLabel(n))}</option>`).join('');
    if (accountsList.includes(curH)) hAccSel.value = curH;
  }
  const qAccSel = document.getElementById('qFilterAcc');
  if (qAccSel) {
    const curQ = qAccSel.value;
    qAccSel.innerHTML = '<option value="">全部账号</option>' + accountsList.map(n => `<option value="${n}">${esc(accLabel(n))}</option>`).join('');
    if (accountsList.includes(curQ)) qAccSel.value = curQ;
  }
  const anaSel = document.getElementById('anaAccount');
  const curAna = anaSel.value;
  anaSel.innerHTML = '<option value="">全部账号</option>' + accountsList.map(n => `<option value="${n}">${esc(accLabel(n))}</option>`).join('');
  if (accountsList.includes(curAna)) anaSel.value = curAna;
  ['mAccount', 'watchAccount'].forEach(id => {
    const el = document.getElementById(id);
    const cur = el.value;
    el.innerHTML = opts;
    if (accountsList.includes(cur)) el.value = cur;
  });
  renderBatch();
  renderTelegramAccountsInTable();
  syncAllAccountSelectLogos();
}
function renderTelegramAccountsInTable() {
  const tb = document.getElementById('accTableBody');
  if (!tb) return;
  tb.querySelectorAll('tr.tg-acc-row').forEach(tr => tr.remove());
  if (!tgCfg || !Array.isArray(tgCfg.chats) || !tgCfg.chats.length) {
    renderAccTagFilterBar();
    return;
  }
  const html = tgCfg.chats.map((c, i) => `
    <tr class="tg-acc-row" data-acc-tags="${esc((c.tags || []).join('\u001f'))}">
      <td>${(() => { const u = tgProfileUrl(c.chat_id); const ava = accAvatarHtml('/api/accounts/avatar/tg?chat_id=' + encodeURIComponent(c.chat_id), c.name); const tag = `<span class="acc-tag">${TG_LOGO_SVG}${esc(c.name)}</span>`; return u ? `<a class="acc-link" href="${esc(u)}" target="_blank" rel="noopener" title="打开 Telegram 群/频道">${ava}${tag}</a>` : `<span class="acc-link">${ava}${tag}</span>`; })()}</td>
      <td>${renderAccountTagsCell('tg:' + c.chat_id, c.tags)}</td>
      <td><span class="badge ok"><span class="dot"></span>Telegram 直连</span> <span class="muted"><code>${esc(c.chat_id)}</code></span></td>
      <td>${accActiveCell('tg:' + c.chat_id)}</td>
      <td class="num muted">—</td>
      <td class="num muted">—</td>
      <td class="muted">${tgCfg.bot_username ? '@' + esc(tgCfg.bot_username) : '已连接'}</td>
      <td style="white-space:nowrap;">
        <button type="button" class="ghost sm" onclick="tgTest(${i})">发测试消息</button>
        <button type="button" class="ghost sm" onclick="tgRenameChat(${i})">改名</button>
        <button type="button" class="ghost sm" style="color:var(--bad);" onclick="tgRemoveChat(${i})">移除</button>
      </td>
    </tr>`).join('');
  tb.insertAdjacentHTML('beforeend', html);
  renderAccTagFilterBar();
}
function showAccountConnection(mode) {
  const viaBuffer = mode === 'buffer';
  document.getElementById('accountBufferPanel').hidden = !viaBuffer;
  document.getElementById('accountDirectPanel').hidden = viaBuffer;
  for (const [id, active] of [['accountModeBuffer', viaBuffer], ['accountModeDirect', !viaBuffer]]) {
    const button = document.getElementById(id);
    button.setAttribute('aria-pressed', String(active));
    button.classList.toggle('sec', !active);
  }
}
function showDirectAccountPlatform() {
  const telegram = document.getElementById('directAccountPlatform').value === 'telegram';
  document.getElementById('directBluesky').hidden = telegram;
  document.getElementById('directTelegram').hidden = !telegram;
}
function openTelegramConnection() {
  switchTab('account-mgr');
  showAccountConnection('direct');
  const sel = document.getElementById('directAccountPlatform');
  if (sel) { sel.value = 'telegram'; showDirectAccountPlatform(); }
  tgLoadSettings();
  const tok = document.getElementById('tgToken');
  if (tok) tok.focus({preventScroll: true});
}
async function addBskyAccount(event) {
  event.preventDefault();
  const button = document.getElementById('bskyAddBtn');
  const message = document.getElementById('bskyMsg');
  button.disabled = true;
  button.textContent = '验证中…';
  message.textContent = '';
  try {
    const data = await postJson('/api/bsky-accounts', {
      name: document.getElementById('bskyName').value.trim(),
      handle: document.getElementById('bskyHandle').value.trim(),
      app_password: document.getElementById('bskyPass').value.trim(),
      pds_url: document.getElementById('bskyPds').value.trim() || 'https://bsky.social',
      self_label: document.getElementById('bskyLabel').value,
    });
    document.getElementById('bskyName').value = '';
    document.getElementById('bskyHandle').value = '';
    document.getElementById('bskyPass').value = '';
    message.textContent = '已连接 ' + data.name + ' (@' + data.handle + ')';
    await loadAccounts();
  } catch (error) {
    message.textContent = error.message || '连接失败';
  } finally {
    button.disabled = false;
    button.textContent = '连接 Bluesky';
  }
}
async function renameAccount(oldName) {
  const raw = prompt(`修改账号 [${oldName}] 的别名（支持英文字母、数字、下划线、短横线）：`, oldName);
  if (raw === null) return;
  const newName = raw.trim();
  if (!newName || newName === oldName) return;
  const r = await fetch(`/api/accounts/${encodeURIComponent(oldName)}/rename`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ new_name: newName })
  });
  const data = await r.json();
  if (r.ok) {
    await loadAccounts();
    if (typeof loadWatchRules === 'function') loadWatchRules();
    if (typeof loadPosts === 'function') loadPosts();
    if (typeof loadHistory === 'function') loadHistory();
  } else {
    alert(data.detail || '改名失败');
  }
}
async function updateBskyLabel(name, lbl) {
  const r = await fetch(`/api/bsky-accounts/${encodeURIComponent(name)}/label`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ self_label: lbl })
  });
  if (r.ok) {
    loadAccounts();
  } else {
    alert('更新标签失败');
  }
}
async function delBskyAccount(name) { return delAccount(name); }
async function openBufferModal() {
  const cfg = await fetch('/api/buffer-settings').then(x => x.json());
  bufferCfgCache = cfg;
  document.getElementById('bufKeyStatus').innerHTML = cfg.has_api_key ? `<span class="badge ok">已配置 ${esc(cfg.api_key_masked)}</span>` : '<span class="badge warn">未配置</span>';
  document.getElementById('bufApiKey').value = '';
  document.getElementById('bufMediaBase').value = cfg.public_media_base || '';
  renderBufChannels(cfg.channel_map || {});
  if (currentTab !== 'account-mgr') switchTab('account-mgr');
}
let bufferCfgCache = null;
function renderBufChannels(mapObj) {
  const keys = Object.keys(mapObj || {});
  const platforms = bufferCfgCache?.channel_platforms || {};
  const channelLabel = name => name + ' · ' + (PLATFORM_NAMES[platforms[name]] || 'X');
  document.getElementById('bufChannelList').textContent = keys.map(channelLabel).join(', ');
  const tb = document.getElementById('bufAccountRows');
  const logins = (bufferCfgCache && bufferCfgCache.buffer_accounts) || [];
  if (!logins.length) {
    tb.innerHTML = '<tr><td colspan="4" class="empty">暂无 Buffer 连接。填入 API Key 后选择「连接并导入频道」。</td></tr>';
    return;
  }
  tb.innerHTML = logins.map(a => `
    <tr>
      <td><strong>${esc(a.label)}</strong>${a.org_name ? `<div class="muted">${esc(a.org_name)}</div>` : ''}</td>
      <td class="muted">${esc(a.api_key_masked)}</td>
      <td>${a.channels.length ? a.channels.map(n => `<span class="badge ok" style="margin:2px 6px 2px 0;">${esc(channelLabel(n))}</span>`).join('') : '<span class="muted">暂无，点上方「同步」</span>'}</td>
      <td style="text-align:right;white-space:nowrap;">${a.id === 'main' ? '<span class="muted">主账号</span>' : `<button type="button" class="del" onclick="deleteBufferAccount('${esc(a.id)}', '${esc(a.label)}')">移除</button>`}</td>
    </tr>`).join('');
}
async function addBufferAccount(event) {
  event.preventDefault();
  const btn = document.getElementById('bufNewBtn');
  btn.disabled = true;
  btn.textContent = '验证中…';
  try {
    const r = await fetch('/api/buffer-accounts', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ label: document.getElementById('bufNewLabel').value, api_key: document.getElementById('bufNewKey').value }),
    });
    const data = await r.json();
    if (!r.ok) throw new Error(data.detail || '添加失败');
    document.getElementById('bufNewLabel').value = '';
    document.getElementById('bufNewKey').value = '';
    toast(`已添加 Buffer 账号${data.org_name ? '「' + data.org_name + '」' : ''}，绑定 ${data.channels.length} 个频道`, 'success');
    await openBufferModal();
    loadAccounts();
  } catch (e) {
    toast(e.message || '添加失败', 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = '连接并导入频道';
  }
}
async function deleteBufferAccount(id, label) {
  if (!confirm(`移除 Buffer 账号「${label}」？它下面的频道绑定会一起删除，队列里这些账号的待发内容将无法发送。`)) return;
  const r = await fetch('/api/buffer-accounts/' + encodeURIComponent(id), { method: 'DELETE' });
  const data = await r.json();
  if (!r.ok) { toast(data.detail || '移除失败', 'error'); return; }
  toast('已移除' + (data.removed_channels.length ? '，解绑：' + data.removed_channels.join(', ') : ''), 'success');
  await openBufferModal();
  loadAccounts();
}
async function saveBufferConfig() {
  const body = { public_media_base: document.getElementById('bufMediaBase').value.trim() };
  const k = document.getElementById('bufApiKey').value.trim();
  if (k) body.api_key = k;
  const r = await fetch('/api/buffer-settings', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
  });
  if (r.ok) {
    toast('Buffer 设置已保存', 'success');
    openBufferModal();
  } else {
    alert('保存失败');
  }
}
async function syncBufferChannels() {
  document.getElementById('bufSyncMsg').innerText = '正在同步 Buffer 频道...';
  const r = await fetch('/api/buffer-settings/sync-channels', { method: 'POST' });
  const data = await r.json();
  if (r.ok) {
    document.getElementById('bufSyncMsg').innerText = data.summary || '同步完成';
    await openBufferModal();
    loadAccounts();
  } else {
    document.getElementById('bufSyncMsg').innerText = data.detail || '同步失败';
  }
}
async function loadArchivedAccounts() {
  const body = document.getElementById('archivedAccountBody');
  if (!body) return;
  try {
    const rows = await fetch('/api/archived-accounts').then(r => r.json());
    body.innerHTML = rows.length ? rows.map(row => `<tr><td>${esc(row.name)}</td><td>${esc(row.platform)}</td>
      <td>${fmtDt(row.archived_at)}</td><td class="num">${row.post_count}</td><td class="num">${row.analytics_count}</td>
      <td><button type="button" class="del" onclick="delArchivedAccount('${esc(row.name)}')">彻底删除</button></td></tr>`).join('')
      : '<tr><td colspan="6" class="muted">暂无历史账号</td></tr>';
  } catch { body.innerHTML = '<tr><td colspan="6" class="status-failed">读取历史账号失败</td></tr>'; }
}
async function delArchivedAccount(name) {
  if (!confirm(`彻底删除历史账号 [${name}] 及其帖子与分析记录？此操作无法撤销。`)) return;
  const response = await fetch(`/api/accounts/${encodeURIComponent(name)}?keep_history=false`, {method:'DELETE'});
  const data = await response.json();
  if (!response.ok) { alert(data.detail || '删除失败'); return; }
  await Promise.all([loadArchivedAccounts(), loadHistory(), loadAnalytics(), loadSummary()]);
}
async function delAccount(name) {
  const keep = confirm(`移除账号 [${name}]？\n\n确定：保留帖子和分析，移入“历史账号”。\n取消：继续选择是否彻底删除。`);
  if (!keep && !confirm(`彻底删除账号 [${name}] 的帖子、分析及素材使用记录？此操作无法撤销。`)) return;
  const response = await fetch(`/api/accounts/${encodeURIComponent(name)}?keep_history=${keep}`, {method:'DELETE'});
  const data = await response.json();
  if (!response.ok) { alert(data.detail || '移除失败'); return; }
  await Promise.all([loadAccounts(), loadArchivedAccounts(), loadHistory(), loadAnalytics(), loadSummary()]);
  if (typeof loadWatchRules === 'function') await loadWatchRules();
  if (typeof loadPosts === 'function') await loadPosts();
  toast(keep ? '账号已移入历史账号，历史已保留' : '账号及历史数据已删除', 'success');
}
function onLocalFiles(input) {
  const acc = document.getElementById('mAccount').value || (accountsList[0] || 'default');
  Array.from(input.files || []).forEach((f) => {
    batchItems.push({ account: acc, file: f, nasItem: null, content: '', scheduledAt: calcTime(batchItems.length) });
  });
  input.value = '';
  renderBatch();
}
function fillBySeparator() {
  const raw = document.getElementById('mText').value.replace(/\r\n/g, '\n').trim();
  if (!raw) return;
  const chunks = raw.split(/\n\s*---\s*\n/).map(s => s.trim()).filter(Boolean);
  const acc = document.getElementById('mAccount').value || (accountsList[0] || 'default');
  chunks.forEach((chunk, i) => {
    if (i < batchItems.length) batchItems[i].content = chunk;
    else batchItems.push({ account: acc, file: null, nasItem: null, content: chunk, scheduledAt: calcTime(i) });
  });
  renderBatch();
}
function fillAllRows() {
  const raw = document.getElementById('mText').value.replace(/\r\n/g, '\n').trim();
  if (!raw) { alert('请先在上方文本框输入文案'); return; }
  if (!batchItems.length) { alert('请先选择本地或 NAS 的图片/视频'); return; }
  batchItems.forEach(item => { item.content = raw; });
  renderBatch();
}
function applyBatchAccount() {
  const acc = document.getElementById('mAccount').value;
  batchItems.forEach(item => { item.account = acc; });
  renderBatch();
}
function recalcBatchTimes() {
  batchItems.forEach((item, i) => { item.scheduledAt = calcTime(i); });
  renderBatch();
}
function clearBatch() {
  batchItems = [];
  document.getElementById('mText').value = '';
  document.getElementById('cnt').innerText = '0';
  document.getElementById('mStatus').innerText = '';
  renderBatch();
}
function removeBatchItem(i) {
  batchItems.splice(i, 1);
  renderBatch();
}
function renderBatch() { renderBatchCore(); updateBatchUi(); }
function renderBatchCore() {
  const tbl = document.getElementById('batchTable');
  const tb = document.getElementById('batchBody');
  if (!batchItems.length) { tbl.style.display = 'none'; tb.innerHTML = ''; return; }
  tbl.style.display = 'table';
  tb.innerHTML = batchItems.map((item, i) => {
    const accOpts = accountsList.map(n => `<option value="${n}" ${n === item.account ? 'selected' : ''}>${esc(accLabel(n))}</option>`).join('');
    let mediaHtml = '<span class="muted">纯文字</span>';
    if (item.nasItem) {
      mediaHtml = `<div style="word-break:break-all;">[NAS] ${esc(item.nasItem.name)}</div><div class="muted">${item.nasItem.size_mb} MB</div>`;
    } else if (item.file) {
      mediaHtml = `<div style="word-break:break-all;">[本地] ${esc(item.file.name)}</div><div class="muted">${(item.file.size / 1024 / 1024).toFixed(1)} MB</div>`;
    }
    return `
    <tr>
      <td><select onchange="batchItems[${i}].account=this.value">${accOpts}</select></td>
      <td>${mediaHtml}</td>
      <td><textarea rows="3" style="width:100%;box-sizing:border-box;min-height:68px;" oninput="batchItems[${i}].content=this.value" placeholder="留空则发纯图片/视频...">${item.content.replace(/</g, '&lt;')}</textarea></td>
      <td><input type="datetime-local" value="${item.scheduledAt}" onchange="batchItems[${i}].scheduledAt=this.value" ${document.getElementById('mWeekly').checked ? 'disabled' : ''}></td>
      <td><button type="button" class="del" onclick="removeBatchItem(${i})">删</button></td>
    </tr>`;
  }).join('');
}
async function submitUnified() {
  if (!accountsList.length) { alert('请先在「设置」里同步 Buffer 频道'); return; }
  const acc = document.getElementById('mAccount').value;
  const jitterMins = document.getElementById('mJitterMins').value || '0';
  const delHrs = document.getElementById('mDelHrs').value || '0';
  const delJitterMins = document.getElementById('mDelJitterMins').value || '0';
  const btn = document.getElementById('mSubmitBtn');
  const st = document.getElementById('mStatus');
  const weekly = document.getElementById('mWeekly').checked;

  if (!batchItems.length) {
    const txt = document.getElementById('mText').value.trim();
    if (!txt) { alert('请输入推文内容，或选择图片/视频文件'); return; }
    const fd = new FormData();
    fd.append('account', acc);
    fd.append('content', document.getElementById('mText').value);
    fd.append('scheduled_at', document.getElementById('mStart').value);
    fd.append('use_weekly_calendar', weekly);
    fd.append('jitter_minutes', jitterMins);
    fd.append('delete_after_hours', delHrs);
    fd.append('del_jitter_minutes', delJitterMins);
    fd.append('queue_group', document.getElementById('mGroup').value || '默认队列');
    const r = await fetch('/api/posts', { method: 'POST', body: fd });
    if (r.ok) {
      document.getElementById('mText').value = '';
      document.getElementById('cnt').innerText = '0';
      st.innerText = '';
      toast('已加入排期队列', 'success');
      updateBatchUi();
      loadPosts();
    } else {
      const err = await r.json();
      alert(err.detail || '提交失败');
    }
    return;
  }

  const singleText = document.getElementById('mText').value.replace(/\r\n/g, '\n').trim();
  if (batchItems.length === 1 && !batchItems[0].content.trim() && singleText) {
    batchItems[0].content = singleText;
  }

  btn.disabled = true;
  const failed = [];
  const errors = [];
  const total = batchItems.length;
  for (let i = 0; i < total; i++) {
    btn.textContent = `提交中 ${i + 1} / ${batchItems.length}…`;
    const fd = new FormData();
    fd.append('account', batchItems[i].account || accountsList[0]);
    fd.append('content', batchItems[i].content.trim());
    fd.append('scheduled_at', batchItems[i].scheduledAt);
    fd.append('use_weekly_calendar', weekly);
    fd.append('jitter_minutes', jitterMins);
    fd.append('delete_after_hours', delHrs);
    fd.append('del_jitter_minutes', delJitterMins);
    fd.append('queue_group', document.getElementById('mGroup').value || '默认队列');
    if (batchItems[i].nasItem) fd.append('nas_path', batchItems[i].nasItem.rel_path);
    else if (batchItems[i].file) fd.append('image', batchItems[i].file);
    try {
      const r = await fetch('/api/posts', { method: 'POST', body: fd });
      if (!r.ok) {
        const error = await r.json();
        throw new Error(typeof error.detail === 'string' ? error.detail : '提交失败');
      }
    } catch (error) {
      failed.push(batchItems[i]);
      errors.push('第 ' + (i + 1) + ' 条：' + error.message);
    }
  }
  btn.disabled = false;
  btn.textContent = '加入排期队列';
  batchItems = failed;
  st.innerText = errors.join('；');
  toast('已加入队列：' + (total - failed.length) + ' / ' + total + ' 条', failed.length ? 'error' : 'success');
  if (!failed.length) {
    document.getElementById('mText').value = '';
    document.getElementById('cnt').innerText = '0';
  }
  renderBatch();
  loadPosts();
}
async function loadHealth() {
  try {
    const r = await fetch('/health').then(x => x.json());
    document.getElementById('clock').innerText = 'NAS 时间 ' + r.now.replace('T', ' ').slice(0, 19) + (r.tz ? ' (' + r.tz + ')' : '');
  } catch {
    document.getElementById('clock').innerText = '⚠ 无法连接后台';
  }
}
let historyCache = [];
async function loadHistory() {
  const acc = document.getElementById('histFilterAcc') ? document.getElementById('histFilterAcc').value : '';
  const incF = document.getElementById('histIncFailed') ? document.getElementById('histIncFailed').checked : false;
  historyCache = await fetch(`/api/history?account=${encodeURIComponent(acc)}&include_failed=${incF}`).then(x => x.json());
  renderHistoryTable();
}
function renderHistoryTable() {
  const fGrp = document.getElementById('histFilterGroup').value;
  const fMedia = document.getElementById('histFilterMedia').value;
  const fFrom = document.getElementById('histFilterFrom').value;
  const fTo = document.getElementById('histFilterTo').value;
  const fKw = document.getElementById('histFilterKw').value.trim().toLowerCase();

  const all = historyCache.filter(p => {
    if (fGrp && (p.queue_group || '默认队列') !== fGrp) return false;
    if (fMedia) {
      const hasMedia = !!p.image_path;
      const isVid = isVideoFile(p.file_name || p.image_path);
      if (fMedia === 'video' && (!hasMedia || !isVid)) return false;
      if (fMedia === 'image' && (!hasMedia || isVid)) return false;
      if (fMedia === 'text' && hasMedia) return false;
    }
    const day = (p.sent_at || p.scheduled_at || '').slice(0, 10);
    if (fFrom && day < fFrom) return false;
    if (fTo && day > fTo) return false;
    if (fKw) {
      const hay = [p.content, p.file_name, p.sha256, p.remote_post_id, p.account, p.queue_group, p.error_msg].join(' ').toLowerCase();
      if (!hay.includes(fKw)) return false;
    }
    return true;
  });

  document.getElementById('histCount').innerText = `共 ${all.length} 条`;
  const tb = document.getElementById('histTableBody');
  const sig = [fGrp, fMedia, fFrom, fTo, fKw, document.getElementById('histFilterAcc').value, document.getElementById('histIncFailed').checked].join('|');
  const { rows } = pageSlice('hist', all, sig);
  if (!rows.length) {
    tb.innerHTML = '<tr><td colspan="7" class="empty">暂无历史发送记录</td></tr>';
    return;
  }
  tb.innerHTML = rows.map(p => {
    const dtStr = fmtDt(p.sent_at || p.scheduled_at);
    const mediaCell = renderMediaCellHtml({ sha: p.sha256 || '', postId: p.id, name: p.file_name || '', imagePath: p.image_path || '' });
    return `
      <tr>
        <td style="white-space:nowrap;">${dtStr}</td>
        <td><div>${accBadgeHtml(p.account || 'default')}</div><div class="muted" style="margin-top:3px;">${esc(p.queue_group || '默认队列')}</div></td>
        <td style="min-width:190px;max-width:220px;">${mediaCell}</td>
        <td style="min-width:180px;"><div class="clamp" title="${esc(p.content || '')}">${p.content ? esc(p.content) : '<span class="muted">(纯媒体无文字)</span>'}</div>${p.error_msg ? `<div class="muted" style="color:var(--bad);">${esc(p.error_msg)}</div>` : ''}</td>
        <td class="num">${p.likes || 0} / ${p.reposts || 0} / ${p.replies || 0}</td>
        <td class="status-${p.status}">${STATUS_LABELS[p.status] || p.status}</td>
        <td style="white-space:nowrap;">
          <button type="button" class="sec sm" onclick="openHistoryRepostModal(${p.id})">重发</button>
        </td>
      </tr>`;
  }).join('');
}
const STATUS_LABELS = { pending: '待发', running: '发送中', uncertain: '待核对', sent: '已发', failed: '失败', deleted_on_x: '已从X删', weekly: '等待周排期' };
function openHistoryRepostModal(postId) {
  const p = historyCache.find(x => x.id === postId);
  if (!p) return;
  if (!postsCache.some(x => x.id === postId)) postsCache.push(p);
  openPostRepostModal(postId);
}
let postsCache = [];
function resetQueueFilters() {
  document.getElementById('qFilterAcc').value = '';
  document.getElementById('qFilterStatus').value = 'open';
  document.getElementById('qFilterMedia').value = '';
  document.getElementById('qFilterDelPlan').value = '';
  document.getElementById('qFilterFrom').value = '';
  document.getElementById('qFilterTo').value = '';
  document.getElementById('qFilterKw').value = '';
  document.getElementById('qFilterSort').value = 'sched_asc';
  document.getElementById('qShowRules').checked = true;
  renderPostsTable();
  renderCalendar();
}
function isVideoFile(pathStr) {
  return /\.(mp4|mov|m4v|webm)$/i.test(pathStr || '');
}
function renderPostsTable() {
  const fAcc = document.getElementById('qFilterAcc').value;
  const fSt = document.getElementById('qFilterStatus').value;
  const fMedia = document.getElementById('qFilterMedia').value;
  const fDel = document.getElementById('qFilterDelPlan').value;
  const fFrom = document.getElementById('qFilterFrom').value;
  const fTo = document.getElementById('qFilterTo').value;
  const fKw = document.getElementById('qFilterKw').value.trim().toLowerCase();
  const fSort = document.getElementById('qFilterSort').value;

  let all = postsCache.filter(p => {
    if (fAcc && p.account !== fAcc) return false;
    if (fSt === 'open') { if (!['pending', 'running', 'failed', 'weekly'].includes(p.status)) return false; }
    else if (fSt && p.status !== fSt) return false;
    if (fMedia) {
      const hasMedia = !!p.image_path;
      const isVid = isVideoFile(p.file_name || p.image_path);
      if (fMedia === 'video' && (!hasMedia || !isVid)) return false;
      if (fMedia === 'image' && (!hasMedia || isVid)) return false;
      if (fMedia === 'media' && !hasMedia) return false;
      if (fMedia === 'text' && hasMedia) return false;
    }
    if (fDel === 'auto_del' && !p.delete_at) return false;
    if (fDel === 'keep' && p.delete_at) return false;
    if (p.status === 'weekly' && (fFrom || fTo)) return false;
    const schedDay = (p.scheduled_at || '').slice(0, 10);
    if (fFrom && schedDay < fFrom) return false;
    if (fTo && schedDay > fTo) return false;
    if (fKw) {
      const hay = [p.content, p.file_name, p.image_path, p.sha256, p.error_msg, p.account, p.queue_group].join(' ').toLowerCase();
      if (!hay.includes(fKw)) return false;
    }
    return true;
  });

  if (fSort === 'sched_asc') {
    all.sort((a, b) => (a.scheduled_at || '').localeCompare(b.scheduled_at || '') || a.id - b.id);
  } else if (fSort === 'id_desc') {
    all.sort((a, b) => b.id - a.id);
  } else {
    all.sort((a, b) => (b.scheduled_at || '').localeCompare(a.scheduled_at || '') || b.id - a.id);
  }

  document.getElementById('qFilterCount').innerText = `显示 ${all.length} / ${postsCache.length} 条`;
  lastQueueFiltered = all;
  updateQueuePauseBtn();
  const tb = document.getElementById('tbody');
  const sig = [activeQueueGroup, fAcc, fSt, fMedia, fDel, fFrom, fTo, fKw, fSort].join('|');
  const { rows } = pageSlice('queue', all, sig);
  if (!rows.length) {
    tb.innerHTML = `<tr><td colspan="6" class="empty">${postsCache.length ? '没有符合筛选条件的记录' : '队列是空的。去「新建发帖」或设置「自动取料」规则。'}</td></tr>`;
    return;
  }
  tb.innerHTML = rows.map(p => `
    <tr>
      <td style="white-space:nowrap;">${p.status === 'weekly' ? '等待周排期' : fmtDt(p.scheduled_at)}</td>
      <td><div>${accBadgeHtml(p.account || 'default')}</div><div class="muted" style="margin-top:3px;">${esc(p.queue_group || '默认队列')}</div></td>
      <td style="min-width:190px;max-width:220px;">${renderMediaCellHtml({ sha: p.sha256 || '', postId: p.id, name: p.file_name || '', imagePath: p.image_path || '' })}</td>
      <td style="min-width:180px;"><div class="clamp" title="${esc(p.content || '')}">${p.content ? esc(p.content) : '<span class="muted">(纯媒体无文字)</span>'}</div>
        ${p.error_msg ? `<div class="muted" style="color:var(--bad);">${esc(p.error_msg)}</div>` : ''}
      </td>
      <td class="status-${p.status}">${STATUS_LABELS[p.status] || p.status}${p.status === 'pending' && queuePaused.includes(p.account) ? '<div class="muted">账号已暂停</div>' : ''}</td>
      <td style="white-space:nowrap;">
        ${['pending', 'failed'].includes(p.status) ? `<button type="button" class="sec sm" onclick="openEditPost(${p.id})">编辑</button> <button type="button" class="sm" onclick="sendNow(${p.id})">立即发</button> ` : ''}
        <button type="button" class="sec sm" onclick="openPostRepostModal(${p.id})">重发</button>
        ${p.tweet_url ? `<a href="${esc(p.tweet_url)}" target="_blank" style="margin:0 4px;">推文</a>` : ''}
        ${p.screenshot_path ? `<a href="/screenshots/${esc(p.screenshot_path)}" target="_blank" style="margin:0 4px;">截图</a>` : ''}
        <button type="button" class="del" onclick="delPost(${p.id})">移出</button>
      </td>
    </tr>`).join('');
}
async function loadPosts() {
  postsCache = await fetch(`/api/posts?queue_group=${encodeURIComponent(activeQueueGroup)}`).then(x => x.json());
  await loadQueuePause();
  renderPostsTable();
}
let lastQueueFiltered = [];
let queuePaused = [];
async function loadQueuePause() {
  try { queuePaused = (await fetch('/api/queue-pause').then(x => x.json())).accounts || []; } catch { queuePaused = []; }
}
function updateQueuePauseBtn() {
  const acc = document.getElementById('qFilterAcc').value;
  const b = document.getElementById('qPauseBtn');
  if (!b) return;
  b.hidden = !acc;
  if (!acc) return;
  const on = queuePaused.some(x => x.toLowerCase() === acc.toLowerCase());
  b.dataset.on = on ? '1' : '0';
  b.innerText = on ? '恢复该账号队列' : '暂停该账号队列';
  b.className = on ? 'sm' : 'ghost sm';
}
async function toggleQueuePause() {
  const acc = document.getElementById('qFilterAcc').value;
  if (!acc) return;
  const wasOn = document.getElementById('qPauseBtn').dataset.on === '1';
  const set = new Set(queuePaused);
  if (wasOn) set.delete(acc); else set.add(acc);
  const r = await fetch('/api/queue-pause', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ accounts: [...set] }) });
  if (!r.ok) { toast('保存失败', 'error'); return; }
  queuePaused = [...set];
  updateQueuePauseBtn(); renderPostsTable();
  toast(wasOn ? '已恢复，该账号的待发推文会继续自动发送' : '已暂停：该账号的待发推文不会自动发送（手动“立即发”仍可用）', 'success');
}
function openEditPost(id) {
  const p = postsCache.find(x => x.id === id);
  if (!p) return;
  editPostId = id;
  document.getElementById('editPostAt').value = fmtLocal(new Date(p.scheduled_at));
  document.getElementById('editPostContent').value = p.content || '';
  document.getElementById('editPostModal').style.display = 'flex';
}
let editPostId = null;
async function saveEditPost(e) {
  e.preventDefault();
  const body = { scheduled_at: document.getElementById('editPostAt').value, content: document.getElementById('editPostContent').value };
  const r = await fetch(`/api/posts/${editPostId}`, { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) { toast(d.detail || '保存失败', 'error'); return; }
  document.getElementById('editPostModal').style.display = 'none';
  toast('已保存', 'success');
  loadPosts();
}
function openBatchResched() {
  const ids = (lastQueueFiltered || []).filter(p => ['pending', 'failed'].includes(p.status));
  if (!ids.length) { toast('当前筛选结果里没有待发或失败的推文', 'error'); return; }
  document.getElementById('batchReschCount').innerText = `将改期 ${ids.length} 条（按现在的发送先后顺序排列，失败的也会一起改）`;
  document.getElementById('batchReschStart').value = fmtLocal(new Date(Date.now() + 10 * 60000));
  document.getElementById('batchReschStep').value = 30;
  document.getElementById('batchReschModal').style.display = 'flex';
}
async function saveBatchResched(e) {
  e.preventDefault();
  const ids = (lastQueueFiltered || []).filter(p => ['pending', 'failed'].includes(p.status)).map(p => p.id);
  const body = { ids, start: document.getElementById('batchReschStart').value, interval_minutes: +document.getElementById('batchReschStep').value };
  const r = await fetch('/api/posts/batch-reschedule', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
  const d = await r.json().catch(() => ({}));
  if (!r.ok) { toast(d.detail || '改期失败', 'error'); return; }
  document.getElementById('batchReschModal').style.display = 'none';
  toast(`已改期 ${d.updated} 条${d.skipped ? `，跳过 ${d.skipped} 条（已发送或正在发送）` : ''}`, 'success');
  loadPosts();
}
async function sendNow(id) {
  await fetch(`/api/posts/${id}/send-now`, { method: 'POST' });
  loadPosts();
  setTimeout(loadPosts, 8000);
}
async function clearSentNow() {
  if (!confirm('确定清空所有已发送/已删除的本地队列记录和截图吗？（不影响 NAS 原素材与指纹库）')) return;
  await fetch('/api/posts-sent', { method: 'DELETE' });
  loadPosts();
}
async function delPost(id) {
  await fetch(`/api/posts/${id}`, { method: 'DELETE' });
  loadPosts();
}
let analysisSources = [];
async function loadAnalysisSources() {
  const select = document.getElementById('analysisSourceAccount');
  const previous = select.value;
  try {
    const response = await fetch('/api/analytics/sources');
    if (!response.ok) throw new Error('无法读取数据源');
    analysisSources = await response.json();
    select.replaceChildren();
    for (const source of analysisSources) {
      select.add(new Option(source.account + ' · ' + PLATFORM_NAMES[source.platform], source.account));
    }
    if (analysisSources.some(source => source.account === previous)) select.value = previous;
    renderAnalysisSource();
  } catch {
    document.getElementById('analysisSourceStatus').textContent = '无法读取数据源';
  }
}
function renderAnalysisSource() {
  const account = document.getElementById('analysisSourceAccount').value;
  const source = analysisSources.find(item => item.account === account);
  document.getElementById('analysisSourceToken').disabled = !source;
  document.getElementById('analysisSourceSave').disabled = !source;
  document.getElementById('analysisSourceRemove').hidden = !source?.connected;
  document.getElementById('analysisSourceStatus').textContent = !source
    ? '先添加 X 或 Threads 发布账号'
    : source.connected ? '授权已保存。到「数据分析」关联原生帖文并同步。' : '尚未配置官方数据授权';
}
async function saveAnalysisSource(event) {
  event.preventDefault();
  const account = document.getElementById('analysisSourceAccount').value;
  const token = document.getElementById('analysisSourceToken');
  const status = document.getElementById('analysisSourceStatus');
  try {
    const response = await fetch('/api/analytics/sources/' + encodeURIComponent(account), {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({access_token: token.value.trim()}),
    });
    if (!response.ok) throw new Error((await response.json()).detail || '保存失败');
    token.value = '';
    await loadAnalysisSources();
  } catch (error) {
    status.textContent = error.message;
  }
}
async function removeAnalysisSource() {
  const account = document.getElementById('analysisSourceAccount').value;
  const response = await fetch('/api/analytics/sources/' + encodeURIComponent(account), {method: 'DELETE'});
  if (response.ok) await loadAnalysisSources();
  else document.getElementById('analysisSourceStatus').textContent = '断开授权失败';
}
async function linkAnalyticsPost(analyticsId) {
  const row = anaRowsSorted.find(item => item.id === analyticsId);
  if (!row?.post_id) return;
  const hint = row.platform === 'x' ? '输入 X 帖文链接或数字 ID' : '输入 Threads API 返回的数字帖文 ID';
  const value = prompt(hint, row.native_id || '');
  if (!value?.trim()) return;
  try {
    const response = await fetch('/api/analytics/posts/' + row.post_id + '/native-id', {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({native_id: value.trim()}),
    });
    if (!response.ok) throw new Error((await response.json()).detail || '关联失败');
    await loadAnalytics();
    toast('已关联。同步数据后可查看平台指标。', 'success');
  } catch (error) {
    toast(error.message, 'error');
  }
}
const ANALYSIS_SOURCE_LABELS = {buffer: 'Buffer', bluesky: 'Bluesky 直连', x: 'X 官方 API', threads: 'Threads 官方 API'};
function formatAnalyticsMetric(value) {
  return value == null ? '—' : value.toLocaleString();
}
let anaRowsSorted = [];
async function loadAnalytics() {
  const acc = document.getElementById('anaAccount').value;
  const sortBy = document.getElementById('anaSort').value;
  let rows = await fetch(`/api/analytics?account=${encodeURIComponent(acc)}`).then(x => x.json());
  analyticsCache = rows;
  if (sortBy === 'sent_desc') {
    rows.sort((a, b) => (Date.parse(b.sent_at || '') || 0) - (Date.parse(a.sent_at || '') || 0) || b.id - a.id);
  } else if (sortBy === 'sent_asc') {
    rows.sort((a, b) => (Date.parse(a.sent_at || '') || 0) - (Date.parse(b.sent_at || '') || 0) || a.id - b.id);
  } else if (sortBy !== 'score') {
    rows.sort((a, b) => (b[sortBy] || 0) - (a[sortBy] || 0));
  }
  anaRowsSorted = rows;
  const sum = rows.reduce((accObj, r) => {
    accObj.views += r.views || 0;
    accObj.likes += r.likes || 0;
    accObj.reposts += r.reposts || 0;
    accObj.replies += r.replies || 0;
    return accObj;
  }, { views: 0, likes: 0, reposts: 0, replies: 0 });
  const comparable = rows.filter(row => row.views > 0 && [row.likes, row.reposts, row.replies].every(value => value != null));
  const measuredViews = comparable.reduce((total, row) => total + row.views, 0);
  const measuredEngagement = comparable.reduce((total, row) => total + row.likes + row.reposts + row.replies, 0);
  const engRate = measuredViews ? ((measuredEngagement / measuredViews) * 100).toFixed(2) + '%' : '—';
  document.getElementById('anaSummary').innerHTML = `
    <span class="badge gray">${rows.length} 条推文</span>
    <span class="badge gray">浏览 ${rows.some(row => row.views != null) ? fmtNum(sum.views) : '—'}</span>
    <span class="badge gray">赞 ${rows.some(row => row.likes != null) ? fmtNum(sum.likes) : '—'}</span>
    <span class="badge gray">转 ${rows.some(row => row.reposts != null) ? fmtNum(sum.reposts) : '—'}</span>
    <span class="badge blue">平均互动率 ${engRate}</span>`;
  renderAnalyticsRows();
}
function renderAnalyticsRows() {
  const tb = document.getElementById('anaTableBody');
  const sig = document.getElementById('anaAccount').value + '|' + document.getElementById('anaSort').value;
  const { rows, offset } = pageSlice('ana', anaRowsSorted, sig);
  const fpUse = {};
  for (const r of anaRowsSorted) if (r.sha256) fpUse[r.sha256] = (fpUse[r.sha256] || 0) + 1;
  if (!rows.length) {
    tb.innerHTML = '<tr><td colspan="12" class="empty">暂无数据，点击右上角「同步所有账号数据」抓取一次</td></tr>';
    return;
  }
  tb.innerHTML = rows.map((r, idx) => {
    const er = r.views > 0 && [r.likes, r.reposts, r.replies].every(value => value != null) ? (((r.likes + r.reposts + r.replies) / r.views) * 100).toFixed(1) + '%' : '—';
    const fpTag = r.sha256 ? `<div class="fp" title="${r.sha256}（点击复制完整指纹）" onclick="copyFp('${r.sha256}')">指纹 ${r.sha256.slice(0, 12)}${fpUse[r.sha256] > 1 ? ` · 发过 ${fpUse[r.sha256]} 次` : ''}</div>` : '';
    return `
      <tr>
        <td class="num"><strong>${offset + idx + 1}</strong></td>
        <td>${accBadgeHtml(r.account)}<div class="muted">${esc(ANALYSIS_SOURCE_LABELS[r.metrics_source] || '待同步')}${r.fetched_at ? ' · ' + esc(fmtDt(r.fetched_at)) : ''}</div></td>
        <td>${r.sha256 ? renderMediaThumbHtml({ sha: r.sha256, postId: r.post_id || null, name: r.file_name || '' }) : '<span class="muted">—</span>'}</td>
        <td style="word-break:break-all;min-width:170px;max-width:240px;"><div>${r.file_name ? esc(r.file_name) : (r.post_id ? '<span class="muted">纯文字</span>' : '<span class="muted" title="从 Buffer 同步回来的推文，本系统没有它的素材文件">外部同步 · 无素材</span>')}</div>${fpTag}</td>
        <td style="min-width:200px;"><div class="clamp" title="${esc(r.content || '')}">${esc(r.content || '')}</div></td>
        <td class="num"><strong>${formatAnalyticsMetric(r.views)}</strong></td>
        <td class="num">${formatAnalyticsMetric(r.likes)}</td>
        <td class="num">${formatAnalyticsMetric(r.reposts)}</td>
        <td class="num">${formatAnalyticsMetric(r.replies)}</td>
        <td class="num">${formatAnalyticsMetric(r.bookmarks)}</td>
        <td class="num">${er}</td>
        <td><div class="row-actions" style="max-width:150px;"><button type="button" class="sec sm" onclick="openRepostModal(${r.id})">重发</button> ${r.post_id && ['x', 'threads'].includes(r.platform) ? '<button type="button" class="sec sm" onclick="linkAnalyticsPost(' + r.id + ')">' + (r.native_id ? '编辑关联' : '关联原生帖文') + '</button>' : ''} ${r.tweet_url ? `<a href="${esc(r.tweet_url)}" target="_blank" style="margin-left:4px;">查看</a>` : ''}</div></td>
      </tr>`;
  }).join('');
}
async function syncAnalytics() {
  const button = document.getElementById('syncAnaBtn');
  const status = document.getElementById('syncAnaStatus');
  if (button.disabled) return;
  button.disabled = true;
  try {
    const response = await fetch('/api/accounts', {cache: 'no-store'});
    if (!response.ok) throw new Error('无法获取账号列表。');
    const accounts = await response.json();
    if (!accounts.length) {
      status.textContent = '请先添加账号。';
      return;
    }
    const results = [];
    for (const [index, account] of accounts.entries()) {
      status.textContent = `正在同步 ${index + 1}/${accounts.length} · ${account.name}`;
      try {
        const response = await fetch('/api/analytics/sync/' + encodeURIComponent(account.name), {method: 'POST'});
        const data = await response.json();
        results.push(account.name + '：' + (response.ok ? data.updated + ' 条' + (data.errors?.length ? '，' + data.errors[0] : '') : (data.detail || '同步失败')));
      } catch {
        results.push(account.name + '：同步失败');
      }
    }
    status.textContent = results.join(' · ');
    await Promise.allSettled([loadAnalytics(), loadSummary()]);
  } catch (error) {
    status.textContent = error.message || '无法开始同步。';
  } finally {
    button.disabled = false;
  }
}
let queueGroups = [];
let textCategories = [];
let activeQueueGroup = '';
let analyticsCache = [];
let repostAnaId = null;
let repostMode = 'analytics';

async function loadQueueGroups() {
  queueGroups = await fetch('/api/queue-groups').then(x => x.json());
  const tabs = document.getElementById('queueGroupTabs');
  const total = queueGroups.reduce((a, b) => a + b.count, 0);
  tabs.replaceChildren(...[{name: '', count: total}, ...queueGroups].map(group => {
    const tab = document.createElement('button');
    tab.type = 'button';
    tab.className = 'side-tab' + (activeQueueGroup === group.name ? ' active' : '');
    tab.textContent = (group.name || '全部') + ' (' + group.count + ')';
    tab.onclick = () => selectQueueGroup(group.name);
    if (group.name && group.name !== '默认队列') {
      const remove = document.createElement('span');
      remove.textContent = ' ×';
      remove.style.opacity = '.6';
      remove.onclick = event => {
        event.stopPropagation();
        delQueueGroup(group.name);
      };
      tab.append(remove);
    }
    return tab;
  }));

  const hGrpSel = document.getElementById('histFilterGroup');
  if (hGrpSel) {
    const curHG = hGrpSel.value;
    hGrpSel.innerHTML = '<option value="">全部分组</option>' + queueGroups.map(g => `<option value="${g.name}">${g.name}</option>`).join('');
    if (queueGroups.some(g => g.name === curHG)) hGrpSel.value = curHG;
  }
  ['mGroup', 'watchGroup', 'repostGroup'].forEach(id => {
    const el = document.getElementById(id);
    if (!el) return;
    const cur = el.value;
    el.replaceChildren(...queueGroups.map(group => new Option(group.name, group.name)));
    if (queueGroups.some(g => g.name === cur)) el.value = cur;
    else if (id === 'repostGroup' && queueGroups.some(g => g.name === '爆款重发')) el.value = '爆款重发';
  });
  await loadTextCategories();
}
async function loadTextCategories() {
  try { textCategories = await fetch('/api/text-categories').then(x => x.json()); } catch { return; }
  for (const [id, label] of [
    ['textSaveCategory', '未分类'], ['draftCategory', '未分类'], ['watchCaptionCategory', '使用规则内文案']
  ]) fillTextCategoryOptions(document.getElementById(id), label);
  updateWatchCaptionSource();
  const filter = document.getElementById('textFilterCategory');
  const previousIndex = filter.selectedIndex;
  fillTextCategoryOptions(filter, '未分类');
  filter.prepend(new Option('全部分类', ''));
  if (previousIndex === 0) filter.selectedIndex = 0;
  for (const o of filter.options) {
    const c = textCategories.find(c => c.name === o.value);
    if (c) o.textContent = `${c.name} (${c.count})`;
  }
}
function modeBadge(ai, account) {
  if (ai && ai.active) return `<span class="badge purple" title="AI 排期发完后自动恢复自动取料">AI 排期中 · 剩 ${ai.remaining} 条${ai.until ? ' · 到 ' + relDay(ai.until) : ''}</span>
    <a href="javascript:void(0)" class="muted" style="font-size:12px;" onclick="endTakeover('${esc(account)}')">提前恢复自动取料</a>`;
  return '<span class="badge ok">自动取料中</span>';
}
async function endTakeover(account) {
  if (!confirm(`恢复 ${account} 的自动取料？已排好的 AI 排期仍会照常发出。`)) return;
  try { await postJson(`/api/ai/takeover/${encodeURIComponent(account)}/end`, {}); toast('已恢复自动取料', 'success'); loadWatchRules(); if (currentTab === 'accounts') loadAccountsLive(); }
  catch (e) { alert(e.message); }
}
function stockText(st, short = false) {
  if (!st || st.remaining == null) return '';
  const low = st.days_left != null && st.days_left < 3;
  const days = st.days_left == null ? '' : (st.days_left >= 100 ? ' · 够用很久' : ` · 约 ${st.days_left} 天`);
  return `<span style="${low ? 'color:var(--bad);font-weight:600;' : ''}">${short ? '余' : '剩'} ${st.remaining} 条${days}${low ? ' ⚠' : ''}</span>`;
}
function lowStockRules() { return watchRulesCache.filter(r => r.enabled && r.stock && r.stock.days_left != null && r.stock.days_left < 3); }
let accLiveData = null;
async function loadAccountsLive(refresh = false) {
  const grid = document.getElementById('accLiveGrid');
  if (!accLiveData) grid.innerHTML = '<div class="muted">加载中…</div>';
  try {
    const r = await fetch('/api/accounts/live' + (refresh ? '?refresh=1' : ''));
    if (!r.ok) throw new Error();
    accLiveData = await r.json();
    renderAccountsLive();
    if (refresh) toast('已刷新 Buffer 状态', 'success');
  } catch { if (!accLiveData) grid.innerHTML = '<div class="muted">加载失败，稍后再试</div>'; }
}
function accHealth(a) {
  const ch = a.channel;
  if (!a.buffer_channel_id) return ['gray', '未绑定', '还没有绑定 Buffer 频道，去「设置」同步 Buffer 频道'];
  if (!ch) return ['gray', '状态未知', a.buffer_error ? 'Buffer 状态读取失败：' + a.buffer_error : '在 Buffer 里找不到这个频道，可能已被移除'];
  if (ch.isDisconnected) return ['bad', '已断开', 'Buffer 与该平台的连接已断开，需要到 Buffer 重新授权这个账号'];
  if (ch.isLocked) return ['bad', '已锁定', 'Buffer 锁定了这个频道（通常是超出套餐频道数），发不出去'];
  if (ch.isQueuePaused) return ['amber', '队列暂停', 'Buffer 里这个频道的发送队列被暂停了'];
  if (a.failed_24h) return ['amber', '有失败', `最近 24 小时有 ${a.failed_24h} 条发送失败`];
  if (a.rules_enabled && !a.sent_24h && !a.pending) return ['amber', '没在发', '自动取料已开启，但 24 小时内没有发出，也没有待发'];
  const lowR = lowStockRules().filter(r => r.account === a.name);
  if (lowR.length) return ['amber', '素材快用完', `取料文件夹只剩 ${lowR[0].stock.remaining} 条新素材，约 ${lowR[0].stock.days_left} 天后断更`];
  return ['ok', '正常', ''];
}
function renderAccountsLive() {
  const d = accLiveData; if (!d) return;
  const list = d.accounts;
  const hs = list.map(accHealth);
  const nBad = hs.filter(h => h[0] === 'bad').length, nWarn = hs.filter(h => h[0] === 'amber').length;
  const nOk = hs.filter(h => h[0] === 'ok').length;
  document.getElementById('accLiveSub').textContent = `${list.length} 个账号 · Buffer 状态检查于 ${fmtDt(d.checked_at).slice(11)}`;
  document.getElementById('accLiveSummary').innerHTML =
    `<span class="badge ok">正常 ${nOk}</span>` + (nWarn ? `<span class="badge amber">需留意 ${nWarn}</span>` : '') +
    (nBad ? `<span class="badge warn">异常 ${nBad}</span>` : '') + (list.length - nOk - nWarn - nBad ? `<span class="badge gray">未知 ${list.length - nOk - nWarn - nBad}</span>` : '') +
    `<span class="muted" style="margin-left:6px;">今日共发 ${list.reduce((s, a) => s + a.sent_today, 0)} 条 · 待发 ${list.reduce((s, a) => s + a.pending, 0)} 条</span>`;
  const badge = document.getElementById('navBadgeAccounts');
  if (badge) { badge.hidden = !(nBad + nWarn); badge.textContent = nBad + nWarn; }
  const liveTagCounts = {};
  list.forEach(a => (a.tags || []).forEach(t => { liveTagCounts[t] = (liveTagCounts[t] || 0) + 1; }));
  const liveTags = Object.keys(liveTagCounts).sort((a, b) => a.localeCompare(b, 'zh-CN'));
  if (activeLiveTagFilter && !liveTagCounts[activeLiveTagFilter]) activeLiveTagFilter = '';
  const liveBar = document.getElementById('accLiveTagFilterBar');
  if (liveBar) {
    if (!liveTags.length) { liveBar.hidden = true; liveBar.innerHTML = ''; }
    else {
      liveBar.hidden = false;
      liveBar.innerHTML = `<span class="muted" style="font-size:12px;">按标签筛选：</span>` +
        `<button type="button" class="tag-pill ${!activeLiveTagFilter ? 'active' : ''}" onclick="setLiveTagFilter('')">全部</button>` +
        liveTags.map(t => {
          const st = esc(t).replace(/'/g, "\\'");
          return `<button type="button" class="tag-pill ${activeLiveTagFilter === t ? 'active' : ''}" onclick="setLiveTagFilter('${st}')">#${esc(t)} <span style="opacity:.75;">${liveTagCounts[t]}</span></button>`;
        }).join('');
    }
  }
  const order = { bad: 0, amber: 1, gray: 2, ok: 3 };
  const rows = list.map((a, i) => [a, hs[i]])
    .filter(([a]) => !activeLiveTagFilter || (a.tags || []).includes(activeLiveTagFilter))
    .sort((x, y) => order[x[1][0]] - order[y[1][0]] || x[0].name.localeCompare(y[0].name));
  document.getElementById('accLiveGrid').innerHTML = rows.map(([a, [lvl, label, why]]) => {
    const ch = a.channel || {};
    const url = ch.externalLink || (a.platform === 'x' ? 'https://x.com/' + encodeURIComponent(a.name) : '');
    const ava = ch.avatar ? `<img class="acc-ava" src="${esc(ch.avatar)}" alt="" referrerpolicy="no-referrer" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'acc-ava',textContent:'${esc(a.name.slice(0, 1).toUpperCase())}'}))">`
                          : `<div class="acc-ava">${esc(a.name.slice(0, 1).toUpperCase())}</div>`;
    const max = Math.max(1, ...a.daily.map(x => x.count));
    const spark = a.daily.map(x => `<i class="${x.count ? '' : 'z'}" style="height:${x.count ? Math.max(8, x.count / max * 100) : 6}%" title="${x.date.slice(5)}：${x.count} 条"></i>`).join('');
    const nextRun = [a.next_post_at && `待发 ${relDay(a.next_post_at)}`, a.next_rule_at && `取料 ${relDay(a.next_rule_at)}`].filter(Boolean).join(' · ');
    const lp = a.last_post;
    const last = lp ? `<div class="acc-last">
        ${lp.sha256 ? `<div class="thumb" style="width:44px;height:44px;" onclick="openMediaPreview('${lp.sha256}', '${esc(lp.file_name || '')}')"><img loading="lazy" src="/api/media/${lp.sha256}/thumb" alt="" onerror="mediaMissing(this)"></div>` : ''}
        <div style="min-width:0;flex:1;"><div class="muted">最近一条 · ${relDay(lp.sent_at)}${lp.views != null ? ` · 浏览 ${fmtNum(lp.views)} · 赞 ${fmtNum(lp.likes)}` : ''}${lp.tweet_url ? ` · <a href="${esc(lp.tweet_url)}" target="_blank" rel="noopener">查看</a>` : ''}</div>
        <div class="clamp">${esc(lp.content || '（纯媒体无文字）')}</div></div></div>` : '<div class="acc-last muted">还没有通过本系统发过推文</div>';
    return `<div class="acc-card ${lvl === 'bad' ? 'bad' : lvl === 'amber' ? 'warnb' : ''}">
      <div class="acc-head">${ava}<div style="min-width:0;"><div class="nm">${url ? `<a href="${esc(url)}" target="_blank" rel="noopener">${esc(ch.displayName || a.name)}</a>` : esc(ch.displayName || a.name)}</div>
        <div class="sub2">${esc(PLATFORM_NAMES[a.platform] || a.platform)} · @${esc(a.name)}${a.buffer_account ? ' · Buffer：' + esc(a.buffer_account) : ''}</div>
        <div style="margin-top:4px;">${renderAccountTagsCell(a.name, a.tags)}</div></div>
        <span class="badge ${lvl === 'bad' ? 'warn' : lvl}">${label}</span></div>
      ${why ? `<div class="acc-alert ${lvl === 'bad' ? '' : 'amber'}">${esc(why)}</div>` : ''}
      <div class="acc-kpis"><div><b>${a.sent_today}</b><span>今日已发</span></div><div><b>${a.sent_7d}</b><span>近 7 天</span></div>
        <div><b>${a.pending}</b><span>待发</span></div><div class="${a.failed ? 'bad' : ''}"><b>${a.failed}</b><span>失败</span></div></div>
      <dl class="acc-meta">
        <dt>近 7 天表现</dt><dd>${a.ana7.n ? `${a.ana7.n} 条 · 浏览 ${fmtNum(a.ana7.views)} · 赞 ${fmtNum(a.ana7.likes)} · 转 ${fmtNum(a.ana7.reposts)}` : '<span class="muted">暂无数据</span>'}</dd>
        <dt>发帖模式</dt><dd>${a.rules_total || (a.ai && a.ai.active) ? modeBadge(a.ai, a.name) : '<span class="muted">没有自动规则</span>'}</dd>
        <dt>自动取料</dt><dd>${a.rules_total ? `${a.rules_enabled} / ${a.rules_total} 条规则开启` : '<span class="muted">没有规则</span>'}</dd>
        ${(() => { const rs = watchRulesCache.filter(r => r.account === a.name && r.enabled && r.stock && r.stock.remaining != null);
          return rs.length ? `<dt>素材余量</dt><dd>${rs.map(r => stockText(r.stock)).join('；')}</dd>` : ''; })()}
        <dt>下一次</dt><dd>${nextRun || '<span class="muted">没有安排</span>'}</dd>
        ${a.last_error ? `<dt>上次失败</dt><dd style="color:var(--bad);">${relDay(a.last_error.scheduled_at)} · ${esc((a.last_error.error_msg || '').slice(0, 80))}</dd>` : ''}
      </dl>
      <div><div class="muted" style="font-size:11.5px;margin-bottom:3px;">近 14 天每日发帖</div><div class="acc-spark">${spark}</div></div>
      ${last}
    </div>`;
  }).join('') || '<div class="muted">还没有账号</div>';
}
async function loadSystemSettings() {
  try { showSystemSettings(await fetch('/api/system-settings').then(r => r.json())); } catch {}
}
function showSystemSettings(d) {
  document.getElementById('sysCooldown').value = d.caption_cooldown_days;
  const b = d.backups || [];
  document.getElementById('bkSummary').textContent = b.length
    ? `每天 04:10 自动备份，保留最近 ${d.backup_keep} 份 · 最近一次 ${fmtDt(b[0].at)}` : `每天 04:10 自动备份，保留最近 ${d.backup_keep} 份 · 还没有备份`;
  document.getElementById('bkList').innerHTML = b.slice(0, 5).map(x => `${esc(x.name)}（${x.size_mb} MB）`).join('<br>') +
    (b.length > 5 ? `<br>… 共 ${b.length} 份，位于 data/backups/` : (b.length ? '<br>位于 data/backups/' : ''));
}
async function saveSystemSettings() {
  try {
    const d = await postJson('/api/system-settings', { caption_cooldown_days: document.getElementById('sysCooldown').value });
    showSystemSettings(d); document.getElementById('sysMsg').textContent = ''; toast('已保存', 'success');
  } catch (e) { document.getElementById('sysMsg').textContent = e.message; }
}
async function backupNow(btn) {
  btn.disabled = true;
  try { await postJson('/api/backups', {}); toast('备份完成', 'success'); await loadSystemSettings(); }
  catch (e) { alert(e.message); } finally { btn.disabled = false; }
}
let apPlan = null;
function initAiPlan() {
  const acc = document.getElementById('apAccount');
  const cur = acc.value;
  acc.replaceChildren(...accountsList.map(n => new Option(accLabel(n), n)));
  if (accountsList.includes(cur)) acc.value = cur;
  const cat = document.getElementById('apCategory');
  const cc = cat.value;
  cat.replaceChildren(new Option('全部文案', ''), ...textCategories.map(c => new Option(`${c.name} (${c.count})`, c.name)));
  if ([...cat.options].some(o => o.value === cc)) cat.value = cc;
  if (!textCategories.length) loadTextCategories().then(() => { if (!cat.options.length || cat.options.length === 1) initAiPlan(); });
}
async function runAiPlan() {
  const btn = document.getElementById('apBtn'), status = document.getElementById('apStatus');
  const account = document.getElementById('apAccount').value;
  if (!account) return alert('请选择账号');
  btn.disabled = true;
  const started = Date.now();
  const tick = () => { status.textContent = `AI 正在分析 ${account} 的历史数据并排期，通常需要 1～2 分钟…（已等待 ${Math.round((Date.now() - started) / 1000)} 秒）`; };
  tick(); const ticker = setInterval(tick, 1000);
  const controller = new AbortController();
  const timeout = setTimeout(() => controller.abort(), 260000);
  try {
    const r = await fetch('/api/ai/plan', { method: 'POST', headers: { 'Content-Type': 'application/json' }, signal: controller.signal,
      body: JSON.stringify({ account, days: +document.getElementById('apDays').value, per_day: +document.getElementById('apPerDay').value,
        category: document.getElementById('apCategory').value, media_cooldown_days: +document.getElementById('apMediaCool').value }) });
    const d = await r.json();
    if (!r.ok) throw new Error(typeof d.detail === 'string' ? d.detail : '生成失败');
    apPlan = { account, ...d, items: d.items.map(x => ({ ...x, on: true })) };
    renderAiPlan();
    status.textContent = `从 ${d.media_pool} 个可用素材、${d.caption_pool} 条文案里排出 ${d.items.length} 条。可以改时间和文案、取消勾选不要的，再点「加入队列」。`;
  } catch (e) {
    status.textContent = controller.signal.aborted ? '等待超时，请减少天数或条数后重试。' : e.message;
  } finally { clearInterval(ticker); clearTimeout(timeout); btn.disabled = false; }
}
function renderAiPlan() {
  const p = apPlan; if (!p) return;
  document.getElementById('apResult').hidden = false;
  document.getElementById('apSummary').innerHTML = `<b>AI 分析（${esc(p.account)}）</b>\n${esc(p.summary)}${p.best_times.length ? '\n<b>最佳时段：</b>' + p.best_times.map(esc).join('、') : ''}${(p.warnings || []).length ? `\n<b>已跳过 ${p.warnings.length} 条（不满足上限或间隔）：</b>\n` + p.warnings.map(w => '· ' + esc(w)).join('\n') : ''}`;
  const g = document.getElementById('apGroup'); const gv = g.value || 'AI 排期';
  const names = [...new Set(['AI 排期', ...queueGroups.map(x => x.name)])];
  g.replaceChildren(...names.map(n => new Option(n === 'AI 排期' && !queueGroups.some(x => x.name === n) ? 'AI 排期（新建）' : n, n)));
  g.value = names.includes(gv) ? gv : 'AI 排期';
  document.getElementById('apRows').innerHTML = p.items.map((x, i) => `
    <tr class="${x.on ? '' : 'off'}">
      <td><input type="checkbox" ${x.on ? 'checked' : ''} onchange="apPlan.items[${i}].on=this.checked;this.closest('tr').classList.toggle('off',!this.checked);apCount()"></td>
      <td><input type="datetime-local" value="${x.at.slice(0, 16)}" onchange="apPlan.items[${i}].at=this.value"><div class="muted" style="font-size:11.5px;margin-top:3px;">${relDay(x.at)}</div></td>
      <td><div style="display:flex;gap:8px;align-items:flex-start;"><div class="thumb" onclick="openMediaPreview('${x.sha}', '${esc(x.file_name)}')"><img loading="lazy" src="/api/media/${x.sha}/thumb" alt="" onerror="mediaMissing(this)"></div>
        <div style="font-size:12px;min-width:0;"><div style="word-break:break-all;">${esc(x.file_name)}</div>${x.fresh ? '<div><span class="badge blue">新素材</span></div>' : `<div class="muted">平均浏览 ${fmtNum(x.avg_views)} · 互动率 ${x.engagement_rate}%</div><div class="muted">${x.last_sent ? '上次发 ' + x.last_sent : ''}</div>`}</div></div></td>
      <td><textarea oninput="apPlan.items[${i}].content=this.value">${esc(x.content)}</textarea><div class="muted" style="font-size:11.5px;">${esc(x.caption_source)}</div></td>
      <td class="muted" style="font-size:12px;min-width:160px;">${esc(x.reason)}</td>
    </tr>`).join('');
  apCount();
}
function apToggleAll(on) { apPlan.items.forEach(x => x.on = on); renderAiPlan(); }
function apCount() {
  const n = apPlan.items.filter(x => x.on).length;
  const b = document.getElementById('apApplyBtn'); b.textContent = `加入队列（${n} 条）`; b.disabled = !n;
}
async function applyAiPlan() {
  const items = apPlan.items.filter(x => x.on);
  if (!items.length) return;
  const grp = document.getElementById('apGroup').value;
  if (!confirm(`把 ${items.length} 条加入 ${apPlan.account} 的「${grp}」队列？`)) return;
  const btn = document.getElementById('apApplyBtn'); btn.disabled = true;
  try {
    const d = await postJson('/api/ai/plan/apply', { account: apPlan.account, queue_group: grp, jitter_minutes: +document.getElementById('apJitter').value,
      takeover: document.getElementById('apTakeover').checked,
      items: items.map(x => ({ sha: x.sha, file_name: x.file_name, content: x.content, at: x.at.length === 16 ? x.at + ':00' : x.at })) });
    toast(`已加入 ${d.added} 条到「${d.queue_group}」${d.errors.length ? `，${d.errors.length} 条失败` : ''}`, d.errors.length ? 'error' : 'success');
    if (d.errors.length) alert('以下没有加入：\n' + d.errors.join('\n'));
    document.getElementById('apResult').hidden = true;
    document.getElementById('apStatus').textContent = `已加入 ${d.added} 条，可在「发送队列」里查看和调整。` +
      (d.takeover && d.takeover.active ? `${apPlan.account} 已切换为「AI 排期中」，自动取料暂停，${d.takeover.remaining} 条发完后自动恢复。` : '');
    loadWatchRules();
    apPlan = null;
    loadQueueGroups(); loadPosts();
  } catch (e) { alert(e.message); btn.disabled = false; }
}
let hmData = null;
async function loadHeatmap() {
  const sel = document.getElementById('hmAccount');
  const cur = sel.value;
  sel.replaceChildren(new Option('全部账号', ''), ...accountsList.map(n => new Option(accLabel(n), n)));
  sel.value = accountsList.includes(cur) ? cur : '';
  try {
    hmData = await fetch(`/api/analytics/heatmap?account=${encodeURIComponent(sel.value)}&days=${document.getElementById('hmDays').value}`).then(r => r.json());
    renderHeatmap();
  } catch { document.getElementById('hmTable').innerHTML = '<tr><td class="muted">加载失败</td></tr>'; }
}
function renderHeatmap() {
  if (!hmData) return;
  const metric = document.getElementById('hmMetric').value;
  const WD = ['周一', '周二', '周三', '周四', '周五', '周六', '周日'];
  const val = c => !c.n ? null : metric === 'n' ? c.n : metric === 'views' ? c.views / c.n : (c.views ? c.eng / c.views * 100 : 0);
  const fmt = v => metric === 'er' ? v.toFixed(1) + '%' : metric === 'n' ? v : fmtNum(Math.round(v));
  const all = [];
  hmData.cells.forEach((row, d) => row.forEach((c, h) => { const v = val(c); if (v != null) all.push({ d, h, v, n: c.n }); }));
  const max = Math.max(1e-9, ...all.map(x => x.v));
  const ranked = all.filter(x => metric === 'n' || x.n >= 3).sort((a, b) => b.v - a.v).slice(0, 3);
  const topSet = new Set(ranked.map(x => x.d + '-' + x.h));
  document.getElementById('hmSub').textContent = `${hmData.total} 条推文`;
  document.getElementById('hmTop').innerHTML = ranked.length && metric !== 'n'
    ? '效果最好的时段：' + ranked.map((x, i) => `<b>${WD[x.d]} ${String(x.h).padStart(2, '0')}:00</b>（${fmt(x.v)}，${x.n} 条）`).join('、')
    : (hmData.total ? '<span class="muted">样本还不够，多发一段时间后再看。</span>' : '<span class="muted">这段时间没有推文数据。先在下方点「同步所有账号数据」。</span>');
  let html = '<tr><th></th>' + Array.from({ length: 24 }, (_, h) => `<th>${h}</th>`).join('') + '</tr>';
  hmData.cells.forEach((row, d) => {
    html += `<tr><th style="white-space:nowrap;padding-right:6px;">${WD[d]}</th>` + row.map((c, h) => {
      const v = val(c);
      if (v == null) return '<td style="background:var(--line2);"></td>';
      const k = Math.pow(v / max, 0.6);
      const bg = `rgba(37,99,235,${(0.12 + k * 0.88).toFixed(2)})`;
      return `<td class="${k > 0.55 ? 'hot' : ''} ${topSet.has(d + '-' + h) ? 'top' : ''}" style="background:${bg};" title="${WD[d]} ${h}:00 · ${c.n} 条 · 平均浏览 ${fmtNum(Math.round(c.views / c.n))} · 互动率 ${c.views ? (c.eng / c.views * 100).toFixed(1) : 0}%"><small>${c.n}</small></td>`;
    }).join('') + '</tr>';
  });
  document.getElementById('hmTable').innerHTML = html;
}
let calData = null, calView = 'week';
function calDayCount() { return calView === 'month' ? 31 : 7; }
function setCalView(v) {
  calView = v === 'month' ? 'month' : 'week';
  document.getElementById('calWeek').classList.toggle('on', calView === 'week');
  document.getElementById('calMonth').classList.toggle('on', calView === 'month');
  document.getElementById('calLegend').hidden = calView === 'month';
  calData = null;
  document.getElementById('calGrid').innerHTML = '<div class="muted">加载中…</div>';
  loadCalendar();
}
async function loadCalendar() {
  const want = calView;
  try {
    const d = await fetch(`/api/schedule/week?days=${calDayCount()}`).then(r => r.json());
    if (want !== calView) return;
    calData = d; renderCalendar();
  }
  catch { document.getElementById('calGrid').innerHTML = '<div class="muted">加载失败</div>'; }
}
function renderCalendar() {
  const d = calData; if (!d) return;
  const box = document.getElementById('calGrid');
  const fAcc = document.getElementById('qFilterAcc').value;
  const fSt = document.getElementById('qFilterStatus').value;
  const fMedia = document.getElementById('qFilterMedia').value;
  const fFrom = document.getElementById('qFilterFrom').value, fTo = document.getElementById('qFilterTo').value;
  const fKw = document.getElementById('qFilterKw').value.trim().toLowerCase();
  const showRules = document.getElementById('qShowRules').checked;
  const grp = activeQueueGroup;
  const days = d.days.filter(ds => (!fFrom || ds >= fFrom) && (!fTo || ds <= fTo));
  const ev = d.events.filter(e => {
    if (fAcc && e.account !== fAcc) return false;
    if (grp && (e.queue_group || '默认队列') !== grp) return false;
    if (e.kind === 'rule') {
      if (!showRules || (fSt && fSt !== 'pending' && fSt !== 'open') || fKw || fMedia === 'text' || fMedia === 'image') return false;
      return true;
    }
    if (fSt && fSt !== 'pending' && fSt !== 'running' && fSt !== 'open') return false;
    if (fMedia) {
      const has = !!e.file_name, vid = isVideoFile(e.file_name || '');
      if (fMedia === 'video' && !(has && vid)) return false;
      if (fMedia === 'image' && !(has && !vid)) return false;
      if (fMedia === 'media' && !has) return false;
      if (fMedia === 'text' && has) return false;
    }
    if (fKw && ![e.title, e.file_name, e.account, e.queue_group].join(' ').toLowerCase().includes(fKw)) return false;
    return true;
  });
  const accs = fAcc ? [fAcc] : [...new Set([...d.accounts, ...d.events.map(e => e.account)])];
  const WD = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];
  const today = d.days[0];
  const month = calView === 'month';
  const label = ds => month ? `${Number(ds.slice(8))}<small>${'日一二三四五六'[new Date(ds + 'T12:00:00').getDay()]}</small>`
    : ds === today ? '今天' : ds === d.days[1] ? '明天' : `${ds.slice(5)} ${WD[new Date(ds + 'T12:00:00').getDay()]}`;
  const span = d.days.length;
  if (!days.length) { box.style.gridTemplateColumns = '1fr'; box.innerHTML = `<div class="muted">所选日期不在未来 ${span} 天内</div>`; document.getElementById('calSub').textContent = ''; return; }
  box.style.gridTemplateColumns = month ? `150px repeat(${days.length}, minmax(30px, 1fr))` : `150px repeat(${days.length}, minmax(110px, 1fr))`;
  let html = '<div></div>' + days.map(ds => `<div class="h ${ds === today ? 'today' : ''}">${label(ds)}</div>`).join('');
  let nPost = 0, nRule = 0; const emptyAccs = [];
  const evIn = a => ev.filter(e => e.account === a && days.includes(e.at.slice(0, 10)));
  for (const a of accs) {
    if (!fAcc && !evIn(a).length) { emptyAccs.push(a); continue; }
    html += `<div class="acc">${accBadgeHtml(a)}</div>`;
    for (const ds of days) {
      const list = ev.filter(e => e.account === a && e.at.slice(0, 10) === ds);
      nPost += list.filter(e => e.kind !== 'rule').length; nRule += list.filter(e => e.kind === 'rule').length;
      if (month) {
        const posts = list.filter(e => e.kind !== 'rule');
        const tip = posts.map(e => `${e.at.slice(11, 16)} ${e.title}`).join('\n');
        html += `<div class="cell m ${posts.length ? '' : 'empty-day'}">${posts.length ? `<span class="mcount" title="${esc(tip)}">${posts.length}</span>` : ''}</div>`;
        continue;
      }
      html += `<div class="cell">${list.length ? `<span class="cnt">${list.length} 条</span>` : ''}${list.map(e =>
        `<span class="chip ${e.kind}" title="${esc((e.queue_group ? '[' + e.queue_group + '] ' : '') + e.title)}">${e.at.slice(11, 16)}</span>`).join('')}</div>`;
    }
  }
  if (emptyAccs.length) html += `<div class="cal-note" style="grid-column:1/-1;">另有 ${emptyAccs.length} 个账号未来 ${days.length} 天没有排期：${emptyAccs.map(esc).join('、')}</div>`;
  box.innerHTML = html;
  const filtered = fAcc || (fSt && fSt !== 'open') || fMedia || fFrom || fTo || fKw || grp || !showRules;
  document.getElementById('calSub').textContent = month
    ? `未来 ${days.length} 天已排期 ${nPost} 条${filtered ? '（已筛选）' : ''}`
    : `已排期 ${nPost} 条 · 预计自动取料 ${nRule} 次${filtered ? '（已筛选）' : ''}`;
}
async function loadMediaSettings() {
  try {
    const d = await fetch('/api/media-settings').then(r => r.json());
    showMediaSettings(d);
  } catch {}
}
function showMediaSettings(d) {
  document.getElementById('msMaxSec').value = d.max_video_seconds;
  document.getElementById('msLongDir').value = d.long_video_dir || '';
  document.getElementById('msLongDirShow').textContent = d.long_video_dir ? `/${d.long_video_dir}/` : '未设置（只跳过，不移动）';
  document.getElementById('msLongClear').hidden = !d.long_video_dir;
  const hint = document.getElementById('msLongHint');
  hint.innerHTML = !d.writable ? '<span style="color:var(--warn);">⚠ 目前后台对 NAS 只有只读权限，需要重建一次才能移动文件</span>'
    : d.long_video_dir ? `新发现的超长视频会移到 /${esc(d.long_video_dir)}/ 下，保留原路径。${d.pending_long ? `另有 ${d.pending_long} 个以前跳过的超长视频还在原处。` : ''}`
    : '留空时只跳过超长视频，不移动';
  document.getElementById('msMoveBtn').disabled = !d.writable || !d.long_video_dir || !d.pending_long;
}
async function saveMediaSettings() {
  const msg = document.getElementById('msMsg');
  try {
    const r = await fetch('/api/media-settings', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ long_video_dir: document.getElementById('msLongDir').value, max_video_seconds: document.getElementById('msMaxSec').value }) });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || '保存失败');
    showMediaSettings(d); msg.textContent = ''; toast('超长视频设置已保存', 'success');
  } catch (e) { msg.textContent = e.message; }
}
async function moveExistingLongVideos() {
  const dir = document.getElementById('msLongDir').value.trim();
  if (!confirm(`把以前跳过的超长视频移到 /${dir}/ 下（保留原目录结构）？`)) return;
  const btn = document.getElementById('msMoveBtn'); btn.disabled = true;
  try {
    const r = await fetch('/api/media-settings/move-existing', { method: 'POST' });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || '移动失败');
    toast(`已移动 ${d.moved} 个超长视频${d.failed.length ? `，${d.failed.length} 个失败` : ''}`, d.failed.length ? 'error' : 'success');
    if (d.failed.length) alert('移动失败：\n' + d.failed.join('\n'));
  } catch (e) { alert(e.message); }
  loadMediaSettings();
}
function selectQueueGroup(name) {
  activeQueueGroup = name;
  loadQueueGroups();
  loadPosts();
  renderCalendar();
}
async function addQueueGroup() {
  const name = prompt('新建队列分组（用来给待发推文分批，如：夜间档、测试组、精选重发）：');
  if (!name?.trim()) return;
  try {
    await createQueueGroup(name.trim());
  } catch (error) {
    alert(error.message || '无法创建分组。');
  }
}
async function createQueueGroup(name) {
  const response = await fetch('/api/queue-groups', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name })
  });
  if (!response.ok) {
    const error = await response.json();
    throw new Error(error.detail || '无法创建队列分组');
  }
  const group = await response.json();
  await loadQueueGroups();
  return group.name;
}
async function createTextCategory(name) {
  const response = await fetch('/api/text-categories', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name })
  });
  const result = await response.json();
  if (!response.ok) throw new Error(result.detail || '无法创建文案分类');
  await loadTextCategories();
  return result.name;
}
async function addTextCategory() {
  const name = prompt('新建文案分类（用来给文案库里的文案归类，如：推广、按摩、互动）：');
  if (!name?.trim()) return;
  try {
    const category = await createTextCategory(name.trim());
    document.getElementById('textFilterCategory').value = category;
    document.getElementById('textSaveCategory').value = category;
    document.getElementById('draftCategory').value = category;
    await loadTextAssets();
  } catch (error) {
    document.getElementById('textAssetStatus').textContent = error.message || '无法创建分类。';
  }
}
async function renameSelectedTextCategory() {
  const filter = document.getElementById('textFilterCategory');
  const oldName = filter.value;
  if (!oldName) return;
  const name = prompt('文案分类的新名称：', oldName)?.trim();
  if (!name || name === oldName) return;
  const status = document.getElementById('textAssetStatus');
  const button = document.getElementById('renameTextCategory');
  button.disabled = true;
  try {
    const response = await fetch('/api/text-categories/rename', {
      method: 'PUT', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({old_name: oldName, name}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.detail || '重命名失败。');
    await loadTextCategories();
    filter.value = result.name;
    await Promise.all([loadTextAssets(), loadWatchRules()]);
  } catch (error) {
    status.textContent = error.message || '重命名失败。';
  } finally {
    button.disabled = !filter.value;
  }
}
async function deleteSelectedTextCategory() {
  const filter = document.getElementById('textFilterCategory');
  const name = filter.value;
  if (!name) return;
  if (!confirm(`删除文案分类「${name}」？里面的文案不会删除，会移到「未分类」。`)) return;
  const response = await fetch(`/api/text-categories/${encodeURIComponent(name)}`, { method: 'DELETE' });
  const result = await response.json();
  if (!response.ok) { alert(result.detail || '删除文案分类失败'); return; }
  await loadTextCategories();
  filter.selectedIndex = 0;
  await loadTextAssets();
  toast('文案分类已删除', 'success');
}
async function delQueueGroup(name) {
  if (!confirm(`删除队列分组「${name}」？里面的待发推文会移回「默认队列」。`)) return;
  const response = await fetch(`/api/queue-groups/${encodeURIComponent(name)}`, { method: 'DELETE' });
  if (!response.ok) {
    const error = await response.json();
    alert(error.detail || '删除队列分组失败');
    return;
  }
  if (activeQueueGroup === name) activeQueueGroup = '';
  await loadQueueGroups();
  await loadPosts();
  return true;
}
function openRepostModal(anaId) {
  repostMode = 'analytics';
  const r = analyticsCache.find(x => x.id === anaId);
  if (!r) return;
  repostAnaId = anaId;
  document.getElementById('repostMediaInfo').innerText = `素材：${r.file_name || '纯文字'} ${r.sha256 ? '(#' + r.sha256.slice(0, 8) + ')' : ''} · 浏览 ${r.views} · 赞 ${r.likes}`;
  const accSel = document.getElementById('repostAccount');
  accSel.innerHTML = accountsList.map(n => `<option value="${n}" ${n === r.account ? 'selected' : ''}>${esc(accLabel(n))}</option>`).join('');
  document.getElementById('repostAt').value = fmtLocal(new Date(Date.now() + 10 * 60000));
  document.getElementById('repostContent').value = r.content || '';
  document.getElementById('repostNewGroup').value = '';
  if (queueGroups.some(g => g.name === '爆款重发')) document.getElementById('repostGroup').value = '爆款重发';
  syncAllAccountSelectLogos(); document.getElementById('repostModal').style.display = 'flex';
}
function openPostRepostModal(postId) {
  const p = postsCache.find(x => x.id === postId);
  if (!p) return;
  repostMode = 'post';
  repostAnaId = postId;
  document.getElementById('repostMediaInfo').innerText = `原记录 #${p.id} · 素材：${p.file_name || (p.image_path ? p.image_path.split('/').pop() : '纯文字')} ${p.sha256 ? '(#' + p.sha256.slice(0, 8) + ')' : ''}`;
  const accSel = document.getElementById('repostAccount');
  accSel.innerHTML = accountsList.map(n => `<option value="${n}" ${n === p.account ? 'selected' : ''}>${esc(accLabel(n))}</option>`).join('');
  document.getElementById('repostAt').value = fmtLocal(new Date(Date.now() + 10 * 60000));
  document.getElementById('repostContent').value = p.content || '';
  document.getElementById('repostNewGroup').value = '';
  if (queueGroups.some(g => g.name === '爆款重发')) document.getElementById('repostGroup').value = '爆款重发';
  syncAllAccountSelectLogos(); document.getElementById('repostModal').style.display = 'flex';
}
function closeRepostModal() {
  document.getElementById('repostModal').style.display = 'none';
}
async function confirmRepost(e) {
  e.preventDefault();
  if (!repostAnaId) return;
  const grp = document.getElementById('repostNewGroup').value.trim() || document.getElementById('repostGroup').value || '爆款重发';
  const fd = new FormData();
  fd.append('account', document.getElementById('repostAccount').value);
  fd.append('queue_group', grp);
  fd.append('content', document.getElementById('repostContent').value);
  fd.append('scheduled_at', document.getElementById('repostAt').value);
  fd.append('jitter_minutes', document.getElementById('repostJitter').value || '0');
  fd.append('delete_after_hours', document.getElementById('repostDelHrs').value || '0');
  fd.append('del_jitter_minutes', document.getElementById('repostDelJitter').value || '0');
  const url = repostMode === 'post' ? `/api/posts/${repostAnaId}/repost` : `/api/analytics/${repostAnaId}/repost`;
  const r = await fetch(url, { method: 'POST', body: fd });
  if (r.ok) {
    closeRepostModal();
    await loadQueueGroups();
    activeQueueGroup = grp;
    await loadQueueGroups();
    await loadPosts();
    alert(`已重发并放入队列分组「${grp}」`);
  } else {
    const err = await r.json();
    alert(err.detail || '重发失败');
  }
}
async function loadSummary() {
  const data = await fetch('/api/summary').then(x => x.json());
  lastSummary = data;
  const o = data.overall;
  document.getElementById('qQuickStats').innerText = `今日已发 ${o.today_sent} · 待发 ${o.pending} · 失败 ${o.failed} · 累计已发 ${o.total_sent}`;
  const nb = document.getElementById('navBadgeQueue');
  if (o.failed > 0) { nb.hidden = false; nb.className = 'nbadge bad'; nb.textContent = o.failed; nb.title = o.failed + ' 条失败'; }
  else if (o.pending > 0) { nb.hidden = false; nb.className = 'nbadge'; nb.textContent = o.pending; nb.title = o.pending + ' 条待发'; }
  else nb.hidden = true;
  document.getElementById('sumBadges').innerHTML =
    kpiCard('今日已发', o.today_sent) + kpiCard('近 7 天', o.d7_sent) + kpiCard('累计已发', o.total_sent) +
    kpiCard('待发', o.pending) + kpiCard('失败', o.failed, '', o.failed ? 'bad' : '') +
    kpiCard('已用指纹', o.fp_used, `超长跳过 ${o.fp_long}`);
  document.getElementById('sumAccBody').innerHTML = data.by_account.map(a => `
    <tr>
      <td>${accBadgeHtml(a.account)}</td>
      <td class="num"><strong>${a.today_sent}</strong></td>
      <td class="num">${a.d7_sent}</td>
      <td class="num">${a.total_sent}</td>
      <td class="num">${a.pending}</td>
      <td class="num" style="color:${a.failed > 0 ? 'var(--bad)' : 'inherit'};">${a.failed}</td>
      <td class="num hide-sm">${a.deleted_on_x}</td>
      <td class="num hide-sm">${a.fp_used}</td>
      <td class="num hide-sm">${a.fp_long}</td>
      <td class="num">${(a.views || 0).toLocaleString()}</td>
      <td class="num">${(a.likes || 0).toLocaleString()}</td>
    </tr>`).join('');
  renderBars(document.getElementById('sumDaily'), data.daily);
  if (currentTab === 'overview') renderOverview();
}
function applyUserPermissions() {
  if (!currentUser) return;
  for (const key of Object.keys(TAB_META)) {
    const nav = document.getElementById('nav-' + key);
    if (nav) nav.hidden = !hasPerm(key);
  }
  const gPub = document.getElementById('navGroup-publish');
  if (gPub) gPub.hidden = !['manual', 'watch', 'text'].some(hasPerm);
  const gTrk = document.getElementById('navGroup-track');
  if (gTrk) gTrk.hidden = !['queue', 'history', 'accounts', 'analytics'].some(hasPerm);
  const gSys = document.getElementById('navGroup-system');
  if (gSys) gSys.hidden = !['account-mgr', 'archived-accounts', 'settings', 'users'].some(hasPerm);

  const newBtn = document.getElementById('topbarNewPostBtn');
  if (newBtn) newBtn.hidden = currentUser.role === 'viewer' || !hasPerm('manual');
  const roleBadge = document.getElementById('topbarRoleBadge');
  if (roleBadge) {
    if (currentUser.role === 'viewer') {
      roleBadge.hidden = false;
      roleBadge.className = 'badge warn';
      roleBadge.textContent = '只读模式';
    } else {
      roleBadge.hidden = true;
    }
  }
  const box = document.getElementById('navUserBox');
  if (box) {
    const cls = currentUser.role === 'admin' ? 'ok' : (currentUser.role === 'operator' ? 'warn' : '');
    box.hidden = false;
    box.innerHTML = `<span style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap;" title="${esc(currentUser.username)}">${esc(currentUser.display_name || currentUser.username)}</span><span class="badge ${cls}" style="font-size:10px;padding:1px 6px;">${esc(currentUser.role_label || currentUser.role)}</span>`;
  }
}

async function loadMe() {
  try {
    const r = await fetch('/api/me', { cache: 'no-store' });
    if (!r.ok) return;
    currentUser = await r.json();
    usersMeta = {
      role_presets: currentUser.role_presets || {},
      role_labels: currentUser.role_labels || {},
      module_labels: currentUser.module_labels || {},
      modules: currentUser.modules || [],
    };
    applyUserPermissions();
  } catch (e) {}
}

async function loadUsers() {
  const tb = document.getElementById('usersTbody');
  if (!tb) return;
  try {
    const r = await fetch('/api/users', { cache: 'no-store' });
    const d = await r.json();
    if (!r.ok) throw new Error(d.detail || '加载用户失败');
    usersCache = d.users || [];
    usersMeta = {
      role_presets: d.role_presets || usersMeta.role_presets,
      role_labels: d.role_labels || usersMeta.role_labels,
      module_labels: d.module_labels || usersMeta.module_labels,
      modules: d.modules || usersMeta.modules,
    };
    renderUsersTable();
  } catch (e) {
    tb.innerHTML = `<tr><td colspan="6" class="empty">${esc(e.message || '加载失败')}</td></tr>`;
  }
}

function renderUsersTable() {
  const kpis = document.getElementById('usersKpis');
  const total = usersCache.length;
  const enabledCount = usersCache.filter(u => u.enabled).length;
  const adminCount = usersCache.filter(u => u.role === 'admin').length;
  const opCount = usersCache.filter(u => u.role === 'operator').length;
  const viewCount = usersCache.filter(u => u.role === 'viewer').length;
  if (kpis) {
    kpis.innerHTML =
      kpiCard('总用户数', total) +
      kpiCard('已启用', enabledCount) +
      kpiCard('管理员', adminCount) +
      kpiCard('运营', opCount) +
      kpiCard('只读', viewCount);
  }
  const canWrite = currentUser && currentUser.role === 'admin';
  const btnNew = document.getElementById('btnNewUser');
  if (btnNew) btnNew.hidden = !canWrite;
  const tb = document.getElementById('usersTbody');
  if (!usersCache.length) {
    tb.innerHTML = '<tr><td colspan="6" class="empty">暂无用户</td></tr>';
    return;
  }
  tb.innerHTML = usersCache.map(u => {
    const roleCls = u.role === 'admin' ? 'ok' : (u.role === 'operator' ? 'warn' : '');
    const permText = u.role === 'admin'
      ? '<span class="badge ok">全部权限</span>'
      : (u.permissions || []).map(p => `<span class="badge" style="margin:1px 2px;">${esc(usersMeta.module_labels[p] || p)}</span>`).join('');
    const isSelf = currentUser && currentUser.id === u.id;
    const ops = canWrite ? `
      <button type="button" class="ghost sm" onclick="openUserModal(${u.id})">编辑</button>
      <button type="button" class="ghost sm" onclick="openUserPwdModal(${u.id})">改密</button>
      ${isSelf ? '' : `<button type="button" class="ghost sm" onclick="toggleUserEnabled(${u.id}, ${u.enabled ? 'false' : 'true'})">${u.enabled ? '停用' : '启用'}</button>`}
      ${(isSelf || u.username === 'admin') ? '' : `<button type="button" class="ghost sm" style="color:var(--bad);" onclick="deleteUser(${u.id})">删除</button>`}
    ` : '<span class="muted">仅查看</span>';
    return `<tr>
      <td><strong>${esc(u.username)}</strong>${isSelf ? ' <span class="badge ok">当前</span>' : ''}<div class="muted" style="font-size:12px;">${esc(u.display_name || '')}</div></td>
      <td><span class="badge ${roleCls}">${esc(u.role_label || u.role)}</span></td>
      <td style="max-width:340px;">${permText || '<span class="muted">无</span>'}</td>
      <td>${u.enabled ? '<span class="badge ok">启用</span>' : '<span class="badge bad">停用</span>'}</td>
      <td style="font-size:12px;color:#64748b;">${esc(u.last_login_at ? u.last_login_at.replace('T', ' ').slice(0, 16) : '从未登录')}</td>
      <td style="text-align:right;white-space:nowrap;">${ops}</td>
    </tr>`;
  }).join('');
}

function renderUserPermsGrid(selected, disabled) {
  const grid = document.getElementById('umPermsGrid');
  const mods = usersMeta.modules && usersMeta.modules.length ? usersMeta.modules : Object.keys(TAB_META);
  const sel = new Set(selected || []);
  grid.innerHTML = mods.map(m => {
    const label = usersMeta.module_labels[m] || (TAB_META[m] ? TAB_META[m][0] : m);
    return `<label style="display:flex;align-items:center;gap:6px;font-size:13px;cursor:${disabled ? 'not-allowed' : 'pointer'};">
      <input type="checkbox" name="umPerm" value="${esc(m)}" ${sel.has(m) ? 'checked' : ''} ${disabled ? 'disabled' : ''}>
      <span>${esc(label)}</span>
    </label>`;
  }).join('');
}

function onUserRoleChange() {
  const role = document.getElementById('umRole').value;
  const preset = usersMeta.role_presets[role] || [];
  renderUserPermsGrid(preset, role === 'admin');
}

function resetRoleDefaultPerms() {
  onUserRoleChange();
}

function selectAllUserPerms(flag) {
  const role = document.getElementById('umRole').value;
  if (role === 'admin') return;
  document.querySelectorAll('#umPermsGrid input[name="umPerm"]').forEach(cb => { cb.checked = flag; });
}

function openUserModal(userId = null) {
  const modal = document.getElementById('userModal');
  const isEdit = userId !== null;
  document.getElementById('umId').value = isEdit ? String(userId) : '';
  document.getElementById('userModalTitle').textContent = isEdit ? '编辑用户与权限' : '新建用户';
  const unameInput = document.getElementById('umUsername');
  const pwdWrap = document.getElementById('umPasswordWrap');
  const pwdInput = document.getElementById('umPassword');
  if (isEdit) {
    const u = usersCache.find(x => x.id === userId);
    if (!u) return;
    unameInput.value = u.username;
    unameInput.disabled = true;
    pwdWrap.style.display = 'none';
    pwdInput.required = false;
    pwdInput.value = '';
    document.getElementById('umDisplayName').value = u.display_name || '';
    document.getElementById('umRole').value = u.role;
    document.getElementById('umEnabled').checked = !!u.enabled;
    renderUserPermsGrid(u.permissions, u.role === 'admin');
  } else {
    unameInput.value = '';
    unameInput.disabled = false;
    pwdWrap.style.display = '';
    pwdInput.required = true;
    pwdInput.value = '';
    document.getElementById('umDisplayName').value = '';
    document.getElementById('umRole').value = 'operator';
    document.getElementById('umEnabled').checked = true;
    onUserRoleChange();
  }
  modal.style.display = 'flex';
}

function closeUserModal() {
  document.getElementById('userModal').style.display = 'none';
}

async function saveUserForm(event) {
  event.preventDefault();
  const id = document.getElementById('umId').value;
  const role = document.getElementById('umRole').value;
  const perms = [...document.querySelectorAll('#umPermsGrid input[name="umPerm"]:checked')].map(x => x.value);
  const body = {
    display_name: document.getElementById('umDisplayName').value.trim(),
    role,
    permissions: role === 'admin' ? (usersMeta.modules || []) : perms,
    enabled: document.getElementById('umEnabled').checked,
  };
  try {
    let r;
    if (id) {
      r = await fetch(`/api/users/${id}`, { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    } else {
      body.username = document.getElementById('umUsername').value.trim();
      body.password = document.getElementById('umPassword').value;
      r = await fetch('/api/users', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
    }
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || '保存失败');
    closeUserModal();
    toast(id ? '用户已更新' : '用户已创建', 'success');
    await loadUsers();
  } catch (e) {
    alert(e.message || '保存失败');
  }
}

function openUserPwdModal(userId) {
  const u = usersCache.find(x => x.id === userId);
  if (!u) return;
  document.getElementById('upmId').value = String(userId);
  document.getElementById('userPwdTitle').textContent = `重置密码 · ${u.username}`;
  const minLen = u.username === 'admin' ? 12 : 8;
  document.getElementById('upmHint').textContent = `新密码（至少 ${minLen} 位）`;
  const p = document.getElementById('upmPassword');
  const c = document.getElementById('upmConfirm');
  p.minLength = minLen;
  c.minLength = minLen;
  p.value = '';
  c.value = '';
  document.getElementById('userPwdModal').style.display = 'flex';
}

function closeUserPwdModal() {
  document.getElementById('userPwdModal').style.display = 'none';
}

async function saveUserPwd(event) {
  event.preventDefault();
  const id = document.getElementById('upmId').value;
  const p = document.getElementById('upmPassword').value;
  const c = document.getElementById('upmConfirm').value;
  if (p !== c) { alert('两次输入的密码不一致'); return; }
  try {
    const r = await fetch(`/api/users/${id}/password`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ new_password: p }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || '重置失败');
    closeUserPwdModal();
    toast('密码已重置', 'success');
  } catch (e) {
    alert(e.message || '重置失败');
  }
}

async function toggleUserEnabled(userId, nextEnabled) {
  const u = usersCache.find(x => x.id === userId);
  if (!u) return;
  try {
    const r = await fetch(`/api/users/${userId}`, {
      method: 'PUT', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ display_name: u.display_name, role: u.role, permissions: u.permissions, enabled: nextEnabled }),
    });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || '操作失败');
    toast(nextEnabled ? '已启用用户' : '已停用用户', 'success');
    await loadUsers();
  } catch (e) {
    alert(e.message || '操作失败');
  }
}

async function deleteUser(userId) {
  const u = usersCache.find(x => x.id === userId);
  if (!u) return;
  if (!confirm(`确定删除用户「${u.username}」？此操作不可恢复。`)) return;
  try {
    const r = await fetch(`/api/users/${userId}`, { method: 'DELETE' });
    const d = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(d.detail || '删除失败');
    toast('用户已删除', 'success');
    await loadUsers();
  } catch (e) {
    alert(e.message || '删除失败');
  }
}

(async function bootApp() {
  setDefaultTime();
  await loadMe();
  loadSummary();
  loadQueueGroups();
  loadHealth();
  if (hasPerm('overview') || hasPerm('manual') || hasPerm('queue') || hasPerm('history') || hasPerm('accounts') || hasPerm('analytics') || hasPerm('watch')) {
    loadAccounts();
    loadWatchRules();
    loadPosts();
  }
  const APP_BUILD = '__APP_BUILD__';
  async function checkBuild() {
    try {
      const d = await fetch('/api/build', { cache: 'no-store' }).then(r => r.json());
      if (d.build && d.build !== APP_BUILD && !document.getElementById('buildBanner')) {
        const b = document.createElement('div');
        b.id = 'buildBanner';
        b.style.cssText = 'position:fixed;left:50%;bottom:20px;transform:translateX(-50%);z-index:9999;background:#111827;color:#fff;padding:10px 16px;border-radius:10px;box-shadow:0 8px 24px rgba(0,0,0,.25);font-size:13.5px;display:flex;gap:12px;align-items:center;';
        b.innerHTML = '后台已更新到新版本 <button type="button" class="sm" onclick="location.reload()">刷新页面</button>';
        document.body.appendChild(b);
      }
    } catch {}
  }
  setInterval(() => {
    checkBuild();
    loadHealth();
    loadSummary();
    if (hasPerm('overview') || hasPerm('manual') || hasPerm('queue') || hasPerm('history') || hasPerm('accounts') || hasPerm('analytics') || hasPerm('watch')) {
      loadAccounts();
      loadWatchRules();
      loadPosts();
    }
    if (currentTab === 'overview') renderOverview();
    if (currentTab === 'accounts') loadAccountsLive();
  }, 15000);
  switchTab(TAB_META[location.hash.slice(1)] ? location.hash.slice(1) : firstAllowedTab());
})();
</script>
</body>
</html>"""

