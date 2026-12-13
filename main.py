import asyncio
import copy
import gzip
import hashlib
import hmac
import io
import json
import math
import os
import re
import sqlite3
import tempfile
import time
import uuid
import zipfile
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal, Protocol
from urllib.parse import parse_qsl, quote

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.gzip import GZipMiddleware
from pydantic import BaseModel, Field, field_validator

BASE_DIR = Path(__file__).resolve().parent
STYLES_DIR = BASE_DIR / "styles"

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = str(os.environ.get("CHANNEL_ID", "")).strip()
SYNC_CHAT_ID = str(os.environ.get("SYNC_CHAT_ID", "")).strip()
RENDER_PROXY_URL = os.getenv("RENDER_PROXY_URL", "https://api.telegram.org").rstrip("/")
PROXY_SECRET = os.getenv("PROXY_SECRET", "")
SPACE_HOST = os.getenv("SPACE_HOST", "")
WEBAPP_URL = os.getenv("WEBAPP_URL") or (f"https://{SPACE_HOST}" if SPACE_HOST else "")
INIT_DATA_TTL_SEC = int(os.getenv("INIT_DATA_TTL_SEC", "7200"))
PACK_PRICE_STARS = int(os.getenv("PACK_PRICE_STARS", "25"))
RESERVATION_TTL_SEC = int(os.getenv("RESERVATION_TTL_SEC", "120"))
ALLOW_SQLITE_FALLBACK = os.getenv("ALLOW_SQLITE_FALLBACK", "").strip().lower() in {"1", "true", "yes"}


def _resolve_supabase_key() -> str:
    for env_name in ("SUPABASE_SECRET_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY"):
        val = os.getenv(env_name, "").strip()
        if val and not val.startswith("sb_publishable_"):
            return val
    return ""


SUPABASE_URL = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
if SUPABASE_URL and not SUPABASE_URL.startswith(("http://", "https://")):
    SUPABASE_URL = "https://" + SUPABASE_URL
SUPABASE_KEY = _resolve_supabase_key()
SUPABASE_ENABLED = bool(SUPABASE_URL and SUPABASE_KEY)

ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
ALLOWED_USER_IDS = {int(x) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip().isdigit()}

DEFAULT_CACHE = (
    "/data/tg_cache"
    if os.path.isdir("/data") and os.access("/data", os.W_OK)
    else ("/tmp/stixy_cache" if os.name != "nt" else str(Path(tempfile.gettempdir()) / "stixy_cache"))
)
CACHE_DIR = Path(os.getenv("CACHE_DIR", DEFAULT_CACHE)).resolve()
ITEMS_DIR = CACHE_DIR / "items"
PREVIEWS_DIR = CACHE_DIR / "previews_v2"
INDEX_FILE = CACHE_DIR / "index.json"
DB_FILE = CACHE_DIR / "stixy.db"
SEED_DIR = BASE_DIR / "seed"

MAX_TGS_BYTES = 65_536
MAX_CHANNEL_FILE_BYTES = 2 * 1024 * 1024
MAX_ADMIN_ZIP_BYTES = 15 * 1024 * 1024
MAX_ADMIN_ZIP_FILES = 200
MAX_CHANNEL_UNPACKED_BYTES = 4 * 1024 * 1024
MAX_DISK_CACHE_BYTES = int(os.getenv("MAX_DISK_CACHE_BYTES", str(200 * 1024 * 1024)))
MAX_SYNC_MESSAGES = int(os.getenv("MAX_SYNC_MESSAGES", "250"))
ITEM_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
HEX_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")
TEXT_NAME_RE = re.compile(r"textgroup|\bemc\b|emc|text|txt|word|label", re.IGNORECASE)
STICKERSET_LINK_RE = re.compile(r"(?:t\.me/addstickers/|telegram\.me/addstickers/)([a-zA-Z0-9_]{3,64})", re.IGNORECASE)

CATEGORIES = {
    "colored": "Цветные",
    "monochrome": "Монохром",
}

FALLBACK_SVGS = {
    "logo.svg": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 185 44" fill="none">
  <path d="M3.5 15.5Q9.5 11.5 15.5 12.5" stroke="#FFFFFF" stroke-width="4" stroke-linecap="round"/>
  <path d="M34.2 4.5L35.1 9.3L39.7 11L35.4 13.3L35.2 18.2L31.7 14.8L27 16.1L29.1 11.7L26.4 7.7L31.2 8.3Z" fill="#FFFFFF" stroke="#FFFFFF" stroke-width="1.6" stroke-linejoin="round"/>
  <path d="M7.5 25.8Q22 21.5 36.2 20.2C37.5 32.5 29.8 39.5 21 39.8C12.2 40 7.2 33.5 7.5 25.8Z" stroke="#FFFFFF" stroke-width="3.6" stroke-linecap="round" stroke-linejoin="round"/>
  <text x="52" y="31" fill="#FFFFFF" font-family="Unbounded, Arial, sans-serif" font-size="25" font-weight="600" letter-spacing="-0.5">Stixy</text>
</svg>""",
    "filters_inactive.svg": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none">
  <path d="M2 3.5H14L9.5 8.8V12.6L6.5 14V8.8L2 3.5Z" stroke="#FFFFFF" stroke-width="1.4" stroke-linejoin="round"/>
</svg>""",
    "filters_active.svg": """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16" fill="none">
  <path d="M2 3.5H14L9.5 8.8V12.6L6.5 14V8.8L2 3.5Z" fill="#000000" stroke="#000000" stroke-width="1.4" stroke-linejoin="round"/>
</svg>""",
}

TG_API = f"{RENDER_PROXY_URL}/bot{BOT_TOKEN}"
TG_FILE = f"{RENDER_PROXY_URL}/file/bot{BOT_TOKEN}"

http_client: httpx.AsyncClient | None = None
bot_username_cache: str | None = None
resolved_channel_id: str | None = None
resolved_channel_username: str | None = None
catalog_lock = asyncio.Lock()
sync_lock = asyncio.Lock()
lottie_cpu_sem = asyncio.Semaphore(4)
hydrate_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
admin_add_sessions: dict[int, dict] = {}
sync_task: asyncio.Task | None = None
hydrate_task: asyncio.Task | None = None
last_sync_ts: float = 0.0
ignored_channel_msg_ids: dict[int, float] = {}
rate_buckets: dict[str, deque[float]] = defaultdict(deque)


def mark_ignored_channel_msg(mid: int) -> None:
    ignored_channel_msg_ids[mid] = time.monotonic()
    while len(ignored_channel_msg_ids) > 1000:
        oldest = next(iter(ignored_channel_msg_ids))
        ignored_channel_msg_ids.pop(oldest, None)


class TelegramAPIError(RuntimeError):
    def __init__(self, message: str, error_code: int | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.retry_after = retry_after


FiniteFloat = Annotated[float, Field(allow_inf_nan=False)]


class GlyphContour(BaseModel):
    c: bool = True
    v: list[Annotated[list[FiniteFloat], Field(min_length=2, max_length=3)]] = Field(default_factory=list, max_length=350)
    i: list[Annotated[list[FiniteFloat], Field(min_length=2, max_length=3)]] = Field(default_factory=list, max_length=350)
    o: list[Annotated[list[FiniteFloat], Field(min_length=2, max_length=3)]] = Field(default_factory=list, max_length=350)


class StickerSetRequest(BaseModel):
    itemId: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-zA-Z0-9_-]{1,64}$")
    packName: str = Field(..., min_length=3, max_length=64)
    packTitle: str = Field(default="Мои стикеры", max_length=64)
    packType: Literal["emoji", "sticker"] = "emoji"
    emoji: str = Field(default="✨", max_length=12)
    colorMap: dict[str, str] = Field(default_factory=dict)
    text: str = Field(default="", max_length=64)
    rawGlyphs: list[GlyphContour] = Field(default_factory=list, max_length=200)
    rawBounds: list[FiniteFloat] = Field(default_factory=lambda: [0.0, -70.0, 100.0, 10.0], min_length=4, max_length=4)
    textScale: FiniteFloat = Field(default=1.0, ge=0.3, le=2.5)
    textColorOn: bool = False
    textFill: str = Field(default="#FFFFFF", pattern=r"^#[0-9A-Fa-f]{6}$")
    textStroke: str = Field(default="#000000", pattern=r"^#[0-9A-Fa-f]{6}$")
    textStrokeWidth: FiniteFloat = Field(default=0.0, ge=0.0, le=40.0)
    offsetX: FiniteFloat = Field(default=0.0, ge=-220.0, le=220.0)
    offsetY: FiniteFloat = Field(default=0.0, ge=-220.0, le=220.0)
    scale: FiniteFloat = Field(default=1.0, ge=0.2, le=2.5)
    rotation: FiniteFloat = Field(default=0.0, ge=-180.0, le=180.0)

    @field_validator("colorMap")
    @classmethod
    def validate_color_map(cls, value: dict[str, str]) -> dict[str, str]:
        if len(value) > 64:
            raise ValueError("Слишком много замен цветов")
        for k, v in value.items():
            if not HEX_RE.match(k) or not HEX_RE.match(v):
                raise ValueError("Некорректный формат цвета")
        return value


def scrub(msg: str) -> str:
    out = msg
    for secret in (BOT_TOKEN, SUPABASE_KEY, PROXY_SECRET):
        if secret:
            out = out.replace(secret, "[REDACTED]")
    return out


def prune_rate_buckets(window_sec: int = 60) -> None:
    now = time.monotonic()
    for key in list(rate_buckets.keys()):
        q = rate_buckets[key]
        while q and now - q[0] > window_sec:
            q.popleft()
        if not q:
            rate_buckets.pop(key, None)


def check_rate_limit(bucket_key: str, limit: int, window_sec: int = 60) -> None:
    now = time.monotonic()
    q = rate_buckets[bucket_key]
    while q and now - q[0] > window_sec:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "Слишком много запросов, подождите минуту")
    q.append(now)
    if len(rate_buckets) > 256:
        prune_rate_buckets(window_sec)


def proxy_headers() -> dict[str, str]:
    return {"X-Proxy-Secret": PROXY_SECRET} if PROXY_SECRET else {}


async def tg(method: str, **kwargs) -> dict | str | bool:
    assert http_client is not None
    headers = {**proxy_headers(), **kwargs.pop("headers", {})}
    try:
        r = await http_client.post(f"{TG_API}/{method}", headers=headers, **kwargs)
        data = r.json()
    except Exception as e:
        print("TG request failed:", scrub(str(e)))
        raise TelegramAPIError("Ошибка связи с Telegram API")
    if not data.get("ok"):
        params = data.get("parameters") or {}
        raise TelegramAPIError(
            scrub(str(data.get("description", f"Telegram error ({method})"))),
            error_code=data.get("error_code"),
            retry_after=params.get("retry_after"),
        )
    return data["result"]


async def tg_retry(method: str, **kwargs) -> dict | str | bool:
    for attempt in range(4):
        try:
            return await tg(method, **kwargs)
        except TelegramAPIError as e:
            if e.error_code == 429 and e.retry_after and attempt < 3:
                await asyncio.sleep(min(float(e.retry_after) + 0.5, 30.0))
                continue
            raise
    raise TelegramAPIError("Превышен лимит попыток Telegram API")


async def download_tg_file(file_path: str, max_bytes: int = MAX_CHANNEL_FILE_BYTES) -> bytes:
    assert http_client is not None
    clean_path = file_path.lstrip("/")
    async with http_client.stream("GET", f"{TG_FILE}/{clean_path}", headers=proxy_headers()) as r:
        if r.status_code != 200:
            raise RuntimeError("Не удалось скачать файл из канала")
        chunks = bytearray()
        async for chunk in r.aiter_bytes():
            chunks.extend(chunk)
            if len(chunks) > max_bytes:
                raise RuntimeError(f"Файл превышает лимит {max_bytes // (1024 * 1024)} МБ")
        return bytes(chunks)


async def get_bot_username() -> str:
    global bot_username_cache
    if not bot_username_cache:
        me = await tg("getMe")
        bot_username_cache = me["username"]
    return bot_username_cache


# ---------------- SUPABASE REST КЛИЕНТ ----------------
def _sb_headers(prefer: str | None = None) -> dict[str, str]:
    h = {
        "apikey": SUPABASE_KEY,
        "Content-Type": "application/json",
        "User-Agent": "stixy-backend/1.0",
    }
    if SUPABASE_KEY and not SUPABASE_KEY.startswith("sb_"):
        h["Authorization"] = f"Bearer {SUPABASE_KEY}"
    if prefer:
        h["Prefer"] = prefer
    return h


async def sb_request(method: str, path: str, *, prefer: str | None = None, json_body: object = None):
    assert http_client is not None
    url = f"{SUPABASE_URL}/rest/v1/{path.lstrip('/')}"
    r = await http_client.request(method, url, headers=_sb_headers(prefer), json=json_body, timeout=15.0)
    if r.status_code >= 400:
        raise RuntimeError(f"Supabase {r.status_code}: {scrub(r.text[:240])}")
    if r.status_code == 204 or not r.content:
        return None
    return r.json()


async def sb_list_templates() -> list[dict]:
    if not SUPABASE_ENABLED:
        return []
    rows = await sb_request("GET", "stixy_templates?select=*&order=message_id.desc.nullslast,updated_at.desc")
    return rows if isinstance(rows, list) else []


async def sb_get_template(item_id: str) -> dict | None:
    if not SUPABASE_ENABLED:
        return None
    rows = await sb_request("GET", f"stixy_templates?id=eq.{quote(item_id, safe='')}&select=*&limit=1")
    return rows[0] if isinstance(rows, list) and rows else None


async def sb_upsert_template(row: dict) -> None:
    if not SUPABASE_ENABLED:
        return
    try:
        await sb_request(
            "POST",
            "stixy_templates?on_conflict=id",
            prefer="resolution=merge-duplicates,return=minimal",
            json_body=row,
        )
    except Exception as e:
        if "category" in str(e) and "category" in row:
            fallback = {k: v for k, v in row.items() if k != "category"}
            await sb_request(
                "POST",
                "stixy_templates?on_conflict=id",
                prefer="resolution=merge-duplicates,return=minimal",
                json_body=fallback,
            )
            return
        raise


async def sb_delete_template(item_id: str) -> None:
    if not SUPABASE_ENABLED:
        return
    await sb_request("DELETE", f"stixy_templates?id=eq.{quote(item_id, safe='')}")


# ---------------- БАЗА ДАННЫХ ПЛАТЕЖЕЙ (REPOSITORY + ATOMIC RPC / SQLITE DEV) ----------------
class BillingRepository(Protocol):
    async def get_user_state(self, user_id: int) -> tuple[int, list[dict]]: ...
    async def has_pack(self, user_id: int, short_name_lower: str) -> bool: ...
    async def create_invoice(self, payload: str, user_id: int, amount: int) -> None: ...
    async def check_pre_checkout(self, payload: str, user_id: int, currency: str, total_amount: int) -> bool: ...
    async def mark_invoice_paid(self, payload: str, user_id: int, currency: str, total_amount: int, charge_id: str) -> bool: ...
    async def grant_credits(self, user_id: int, count: int) -> int: ...
    async def reserve_pack_credit(
        self, user_id: int, short_name: str, title: str, pack_type: str, *, now: int | None = None
    ) -> dict: ...
    async def commit_pack_reservation(
        self, reservation_id: str, user_id: int, short_name: str, title: str, pack_type: str
    ) -> int: ...
    async def refund_pack_reservation(self, reservation_id: str, user_id: int) -> bool: ...
    async def list_stale_reservations(self, cutoff_ts: int, limit: int = 50) -> list[dict]: ...


def validate_storage_config() -> None:
    if (SPACE_HOST or os.getenv("ENV", "").lower() == "production") and not SUPABASE_ENABLED and not ALLOW_SQLITE_FALLBACK:
        raise RuntimeError(
            "Supabase is required in production (set SUPABASE_URL and SUPABASE_SECRET_KEY / SUPABASE_SERVICE_ROLE_KEY, or ALLOW_SQLITE_FALLBACK=1 for dev)"
        )


def db_conn(db_path: Path | None = None) -> sqlite3.Connection:
    target = db_path or DB_FILE
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=15.0)
    conn.row_factory = sqlite3.Row
    return conn


def init_db(db_path: Path | None = None) -> None:
    with db_conn(db_path) as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                credits INTEGER NOT NULL DEFAULT 0 CHECK (credits >= 0),
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_packs (
                user_id INTEGER NOT NULL,
                short_name TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                pack_type TEXT NOT NULL DEFAULT 'emoji',
                created_at INTEGER NOT NULL,
                PRIMARY KEY (user_id, short_name)
            )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_user_packs_lower_name
            ON user_packs (user_id, lower(short_name))
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS invoices (
                payload TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                amount INTEGER NOT NULL CHECK (amount > 0),
                status TEXT NOT NULL DEFAULT 'pending',
                charge_id TEXT UNIQUE,
                created_at INTEGER NOT NULL,
                paid_at INTEGER
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS pack_reservations (
                id TEXT PRIMARY KEY,
                user_id INTEGER NOT NULL,
                short_name TEXT NOT NULL,
                title TEXT NOT NULL DEFAULT '',
                pack_type TEXT NOT NULL DEFAULT 'emoji',
                status TEXT NOT NULL DEFAULT 'reserved',
                created_at INTEGER NOT NULL,
                updated_at INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE UNIQUE INDEX IF NOT EXISTS idx_pack_res_active
            ON pack_reservations (user_id, lower(short_name))
            WHERE status = 'reserved'
            """
        )


class SupabaseBillingRepo:
    async def get_user_state(self, user_id: int) -> tuple[int, list[dict]]:
        u_rows = await sb_request("GET", f"stixy_users?user_id=eq.{user_id}&select=credits&limit=1")
        credits = int(u_rows[0]["credits"]) if u_rows else 0
        p_rows = await sb_request(
            "GET",
            f"stixy_user_packs?user_id=eq.{user_id}&select=short_name,title,pack_type&order=created_at.desc",
        )
        packs = [
            {"shortName": r["short_name"], "title": r["title"], "packType": r["pack_type"]}
            for r in (p_rows or [])
        ]
        return credits, packs

    async def has_pack(self, user_id: int, short_name_lower: str) -> bool:
        rows = await sb_request("GET", f"stixy_user_packs?user_id=eq.{user_id}&select=short_name")
        return any((r.get("short_name") or "").lower() == short_name_lower for r in (rows or []))

    async def create_invoice(self, payload: str, user_id: int, amount: int) -> None:
        now = int(time.time())
        await sb_request(
            "POST",
            "stixy_invoices",
            prefer="return=minimal",
            json_body={
                "payload": payload,
                "user_id": user_id,
                "amount": amount,
                "status": "pending",
                "created_at": now,
            },
        )

    async def check_pre_checkout(self, payload: str, user_id: int, currency: str, total_amount: int) -> bool:
        if currency != "XTR":
            return False
        rows = await sb_request(
            "GET",
            f"stixy_invoices?payload=eq.{quote(payload, safe='')}&select=user_id,amount,status&limit=1",
        )
        if not rows:
            return False
        row = rows[0]
        return int(row["user_id"]) == user_id and int(row["amount"]) == total_amount and row["status"] == "pending"

    async def mark_invoice_paid(self, payload: str, user_id: int, currency: str, total_amount: int, charge_id: str) -> bool:
        if currency != "XTR" or not charge_id:
            return False
        res = await sb_request(
            "POST",
            "rpc/stixy_mark_invoice_paid",
            json_body={
                "p_payload": payload,
                "p_user_id": user_id,
                "p_currency": currency,
                "p_amount": total_amount,
                "p_charge_id": charge_id,
                "p_now": int(time.time()),
            },
        )
        return bool(res)

    async def grant_credits(self, user_id: int, count: int) -> int:
        res = await sb_request(
            "POST",
            "rpc/stixy_grant_credits",
            json_body={"p_user_id": user_id, "p_delta": count, "p_now": int(time.time())},
        )
        return int(res or 0)

    async def reserve_pack_credit(
        self, user_id: int, short_name: str, title: str, pack_type: str, *, now: int | None = None
    ) -> dict:
        ts = int(time.time()) if now is None else now
        try:
            rows = await sb_request(
                "POST",
                "rpc/stixy_reserve_pack_credit",
                json_body={
                    "p_user_id": user_id,
                    "p_short_name": short_name,
                    "p_title": title[:64],
                    "p_pack_type": pack_type,
                    "p_now": ts,
                },
            )
        except RuntimeError as e:
            if "RESERVATION_CONFLICT" in str(e):
                return {"ok": False, "is_paid": False, "reservation_id": None, "credits": 0, "conflict": True}
            raise
        row = rows[0] if isinstance(rows, list) and rows else {}
        return {
            "ok": bool(row.get("ok")),
            "is_paid": bool(row.get("is_paid")),
            "reservation_id": row.get("reservation_id"),
            "credits": int(row.get("credits") or 0),
            "conflict": bool(row.get("conflict")),
        }

    async def commit_pack_reservation(
        self, reservation_id: str, user_id: int, short_name: str, title: str, pack_type: str
    ) -> int:
        res = await sb_request(
            "POST",
            "rpc/stixy_commit_pack_reservation",
            json_body={
                "p_reservation_id": reservation_id,
                "p_user_id": user_id,
                "p_short_name": short_name,
                "p_title": title[:64],
                "p_pack_type": pack_type,
                "p_now": int(time.time()),
            },
        )
        return int(res or 0)

    async def refund_pack_reservation(self, reservation_id: str, user_id: int) -> bool:
        rows = await sb_request(
            "POST",
            "rpc/stixy_refund_pack_reservation",
            json_body={"p_reservation_id": reservation_id, "p_user_id": user_id, "p_now": int(time.time())},
        )
        row = rows[0] if isinstance(rows, list) and rows else {}
        return bool(row.get("refunded"))

    async def list_stale_reservations(self, cutoff_ts: int, limit: int = 50) -> list[dict]:
        rows = await sb_request(
            "POST",
            "rpc/stixy_list_stale_reservations",
            json_body={"p_cutoff": cutoff_ts, "p_limit": limit},
        )
        return rows if isinstance(rows, list) else []


class SqliteBillingRepo:
    def __init__(self, db_path: Path | None = None):
        self.db_path = db_path
        self._lock = asyncio.Lock()

    def _conn(self) -> sqlite3.Connection:
        return db_conn(self.db_path)

    async def _run(self, fn):
        async with self._lock:
            return await asyncio.to_thread(fn)

    async def get_user_state(self, user_id: int) -> tuple[int, list[dict]]:
        def _op():
            with self._conn() as conn:
                row = conn.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,)).fetchone()
                credits = int(row["credits"]) if row else 0
                rows = conn.execute(
                    "SELECT short_name, title, pack_type FROM user_packs WHERE user_id = ? ORDER BY created_at DESC",
                    (user_id,),
                ).fetchall()
                packs = [
                    {"shortName": r["short_name"], "title": r["title"], "packType": r["pack_type"]}
                    for r in rows
                ]
                return credits, packs

        return await self._run(_op)

    async def has_pack(self, user_id: int, short_name_lower: str) -> bool:
        def _op():
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT 1 FROM user_packs WHERE user_id = ? AND lower(short_name) = ?",
                    (user_id, short_name_lower),
                ).fetchone()
                return row is not None

        return await self._run(_op)

    async def create_invoice(self, payload: str, user_id: int, amount: int) -> None:
        now = int(time.time())

        def _op():
            with self._conn() as conn:
                conn.execute(
                    "INSERT INTO invoices (payload, user_id, amount, status, created_at) VALUES (?, ?, ?, 'pending', ?)",
                    (payload, user_id, amount, now),
                )

        await self._run(_op)

    async def check_pre_checkout(self, payload: str, user_id: int, currency: str, total_amount: int) -> bool:
        if currency != "XTR":
            return False

        def _op():
            with self._conn() as conn:
                row = conn.execute(
                    "SELECT user_id, amount, status FROM invoices WHERE payload = ?",
                    (payload,),
                ).fetchone()
                if not row:
                    return False
                return int(row["user_id"]) == user_id and int(row["amount"]) == total_amount and row["status"] == "pending"

        return await self._run(_op)

    async def mark_invoice_paid(self, payload: str, user_id: int, currency: str, total_amount: int, charge_id: str) -> bool:
        if currency != "XTR" or not charge_id:
            return False
        now = int(time.time())

        def _op():
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                dup = conn.execute("SELECT 1 FROM invoices WHERE charge_id = ?", (charge_id,)).fetchone()
                if dup:
                    conn.rollback()
                    return False
                cur = conn.execute(
                    """
                    UPDATE invoices
                    SET status = 'paid', charge_id = ?, paid_at = ?
                    WHERE payload = ? AND user_id = ? AND amount = ? AND status = 'pending'
                    """,
                    (charge_id, now, payload, user_id, total_amount),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return False
                conn.execute(
                    """
                    INSERT INTO users (user_id, credits, updated_at) VALUES (?, 1, ?)
                    ON CONFLICT(user_id) DO UPDATE SET credits = credits + 1, updated_at = excluded.updated_at
                    """,
                    (user_id, now),
                )
                conn.commit()
                return True

        return await self._run(_op)

    async def grant_credits(self, user_id: int, count: int) -> int:
        now = int(time.time())

        def _op():
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT INTO users (user_id, credits, updated_at) VALUES (?, ?, ?)
                    ON CONFLICT(user_id) DO UPDATE SET credits = MAX(0, credits + ?), updated_at = excluded.updated_at
                    """,
                    (user_id, max(0, count), now, count),
                )
                row = conn.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,)).fetchone()
                conn.commit()
                return int(row["credits"]) if row else 0

        return await self._run(_op)

    async def reserve_pack_credit(
        self, user_id: int, short_name: str, title: str, pack_type: str, *, now: int | None = None
    ) -> dict:
        ts = int(time.time()) if now is None else now

        def _op():
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                urow = conn.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,)).fetchone()
                cur_credits = int(urow["credits"]) if urow else 0
                prow = conn.execute(
                    "SELECT 1 FROM user_packs WHERE user_id = ? AND lower(short_name) = ?",
                    (user_id, short_name.lower()),
                ).fetchone()
                if prow:
                    conn.commit()
                    return {"ok": True, "is_paid": True, "reservation_id": None, "credits": cur_credits, "conflict": False}

                cur = conn.execute(
                    "UPDATE users SET credits = credits - 1, updated_at = ? WHERE user_id = ? AND credits > 0",
                    (ts, user_id),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return {"ok": False, "is_paid": False, "reservation_id": None, "credits": 0, "conflict": False}

                res_id = str(uuid.uuid4())
                try:
                    conn.execute(
                        """
                        INSERT INTO pack_reservations (id, user_id, short_name, title, pack_type, status, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?, 'reserved', ?, ?)
                        """,
                        (res_id, user_id, short_name, title[:64], pack_type, ts, ts),
                    )
                except sqlite3.IntegrityError:
                    conn.rollback()
                    return {"ok": False, "is_paid": False, "reservation_id": None, "credits": cur_credits, "conflict": True}

                conn.commit()
                return {"ok": True, "is_paid": False, "reservation_id": res_id, "credits": cur_credits - 1, "conflict": False}

        return await self._run(_op)

    async def commit_pack_reservation(
        self, reservation_id: str, user_id: int, short_name: str, title: str, pack_type: str
    ) -> int:
        now = int(time.time())

        def _op():
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    UPDATE pack_reservations
                    SET status = 'committed', updated_at = ?
                    WHERE id = ? AND user_id = ? AND status IN ('reserved', 'committed')
                    """,
                    (now, reservation_id, user_id),
                )
                conn.execute(
                    """
                    INSERT OR REPLACE INTO user_packs (user_id, short_name, title, pack_type, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (user_id, short_name, title[:64], pack_type, now),
                )
                row = conn.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,)).fetchone()
                conn.commit()
                return int(row["credits"]) if row else 0

        return await self._run(_op)

    async def refund_pack_reservation(self, reservation_id: str, user_id: int) -> bool:
        now = int(time.time())

        def _op():
            with self._conn() as conn:
                conn.execute("BEGIN IMMEDIATE")
                cur = conn.execute(
                    """
                    UPDATE pack_reservations
                    SET status = 'refunded', updated_at = ?
                    WHERE id = ? AND user_id = ? AND status = 'reserved'
                    """,
                    (now, reservation_id, user_id),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    return False
                conn.execute(
                    """
                    INSERT INTO users (user_id, credits, updated_at) VALUES (?, 1, ?)
                    ON CONFLICT(user_id) DO UPDATE SET credits = credits + 1, updated_at = excluded.updated_at
                    """,
                    (user_id, now),
                )
                conn.commit()
                return True

        return await self._run(_op)

    async def list_stale_reservations(self, cutoff_ts: int, limit: int = 50) -> list[dict]:
        def _op():
            with self._conn() as conn:
                rows = conn.execute(
                    """
                    SELECT id, user_id, short_name, title, pack_type, created_at
                    FROM pack_reservations
                    WHERE status = 'reserved' AND created_at <= ?
                    ORDER BY created_at ASC
                    LIMIT ?
                    """,
                    (cutoff_ts, limit),
                ).fetchall()
                return [dict(r) for r in rows]

        return await self._run(_op)


billing_repo: BillingRepository | None = None
_supabase_repo = SupabaseBillingRepo()
_sqlite_repo = SqliteBillingRepo()


def get_billing_repo() -> BillingRepository:
    if billing_repo is not None:
        return billing_repo
    return _supabase_repo if SUPABASE_ENABLED else _sqlite_repo


async def db_get_user_state(user_id: int) -> tuple[int, list[dict]]:
    return await get_billing_repo().get_user_state(user_id)


async def db_has_pack(user_id: int, short_name_lower: str) -> bool:
    return await get_billing_repo().has_pack(user_id, short_name_lower)


async def db_create_invoice(payload: str, user_id: int, amount: int) -> None:
    await get_billing_repo().create_invoice(payload, user_id, amount)


async def db_check_pre_checkout(payload: str, user_id: int, currency: str, total_amount: int) -> bool:
    return await get_billing_repo().check_pre_checkout(payload, user_id, currency, total_amount)


async def db_mark_invoice_paid(payload: str, user_id: int, currency: str, total_amount: int, charge_id: str) -> bool:
    return await get_billing_repo().mark_invoice_paid(payload, user_id, currency, total_amount, charge_id)


async def db_grant_credits(user_id: int, count: int) -> int:
    return await get_billing_repo().grant_credits(user_id, count)


async def create_stars_invoice_link(user_id: int, pack_title: str) -> str:
    payload = f"stixy:{user_id}:{uuid.uuid4().hex[:16]}"
    await db_create_invoice(payload, user_id, PACK_PRICE_STARS)
    clean_title = (pack_title or "Мой стикерпак").strip()[:32]
    url = await tg(
        "createInvoiceLink",
        json={
            "title": "Стикерпак Stixy",
            "description": f"Создание пака «{clean_title}» любого размера. Добавление следующих стикеров в этот пак — бесплатно.",
            "payload": payload,
            "provider_token": "",
            "currency": "XTR",
            "prices": [{"label": "1 стикерпак", "amount": PACK_PRICE_STARS}],
        },
    )
    return str(url)


async def reconcile_stale_reservations(ttl_sec: int = RESERVATION_TTL_SEC) -> int:
    repo = get_billing_repo()
    cutoff = int(time.time()) - ttl_sec
    stale = await repo.list_stale_reservations(cutoff, limit=50)
    processed = 0
    for row in stale:
        res_id = str(row["id"])
        uid = int(row["user_id"])
        short_name = str(row["short_name"])
        title = str(row.get("title") or "Мои стикеры")
        pack_type = str(row.get("pack_type") or "emoji")
        try:
            await tg("getStickerSet", json={"name": short_name})
            await repo.commit_pack_reservation(res_id, uid, short_name, title, pack_type)
            processed += 1
        except TelegramAPIError as e:
            if "STICKERSET_INVALID" in str(e).upper():
                await repo.refund_pack_reservation(res_id, uid)
                processed += 1
        except Exception as e:
            print("Reservation reconcile warning:", scrub(str(e)))
    return processed


async def reconciliation_loop() -> None:
    while True:
        try:
            await asyncio.sleep(60)
            await reconcile_stale_reservations()
        except asyncio.CancelledError:
            break
        except Exception as e:
            print("Reconciliation loop error:", scrub(str(e)))


# ---------------- ЗАЩИТА ПРЕВЬЮ И СЕРВЕРНАЯ СБОРКА LOTTIE ----------------
def _clamp01(v: float) -> float:
    return max(0.0, min(1.0, float(v)))


def _rgba_to_hex(arr: object) -> str | None:
    if not isinstance(arr, list) or len(arr) < 3:
        return None
    try:
        return "#" + "".join(f"{round(_clamp01(arr[i]) * 255):02X}" for i in range(3))
    except Exception:
        return None


def _hex_to_rgb01(hex_str: str) -> list[float]:
    clean = hex_str.lstrip("#")
    return [
        int(clean[0:2], 16) / 255.0,
        int(clean[2:4], 16) / 255.0,
        int(clean[4:6], 16) / 255.0,
    ]


def _retime_keyframes(obj: object, ratio: float) -> None:
    if isinstance(obj, dict):
        if "t" in obj and isinstance(obj["t"], (int, float)) and ("s" in obj or "e" in obj or "h" in obj):
            obj["t"] = round(float(obj["t"]) * ratio, 1)
        for k, v in obj.items():
            if k in {"ip", "op"} and isinstance(v, (int, float)):
                obj[k] = round(float(v) * ratio, 1)
            elif isinstance(v, (dict, list)):
                _retime_keyframes(v, ratio)
    elif isinstance(obj, list):
        for item in obj:
            _retime_keyframes(item, ratio)


def _quantize_shape_data(sdata: dict) -> None:
    verts = sdata.get("v")
    if not isinstance(verts, list) or not verts:
        return
    max_abs = 0.0
    for pt in verts:
        if isinstance(pt, list) and len(pt) >= 2:
            max_abs = max(max_abs, abs(float(pt[0])), abs(float(pt[1])))
    if max_abs <= 35.0:
        return
    digits = 0 if max_abs > 80.0 else 1
    for key in ("v", "i", "o"):
        arr = sdata.get(key)
        if isinstance(arr, list):
            for pt in arr:
                if isinstance(pt, list) and len(pt) >= 2:
                    pt[0] = round(float(pt[0]), digits)
                    pt[1] = round(float(pt[1]), digits)


def _degrade_preview_shapes(items: object) -> None:
    if not isinstance(items, list):
        return
    for sh in items:
        if not isinstance(sh, dict):
            continue
        if sh.get("ty") == "gr":
            _degrade_preview_shapes(sh.get("it"))
        elif sh.get("ty") == "sh":
            ks = sh.get("ks") or {}
            k = ks.get("k")
            if isinstance(k, dict) and isinstance(k.get("v"), list):
                _quantize_shape_data(k)
            elif isinstance(k, list):
                for kf in k:
                    if isinstance(kf, dict):
                        for key in ("s", "e"):
                            arr = kf.get(key)
                            if isinstance(arr, list) and arr and isinstance(arr[0], dict):
                                _quantize_shape_data(arr[0])


def make_preview_lottie(orig: dict) -> dict:
    data = copy.deepcopy(orig)
    data.pop("tgs", None)

    orig_w = float(data.get("w") or 512)
    orig_h = float(data.get("h") or 512)
    prev_w = 160
    prev_h = max(64, round(orig_h * (prev_w / orig_w)))
    scale_pct = round((prev_w / orig_w) * 100.0, 4)

    orig_fr = float(data.get("fr") or 60)
    if orig_fr <= 0:
        orig_fr = 60.0
    prev_fr = 18.0
    t_ratio = prev_fr / orig_fr

    _retime_keyframes(data, t_ratio)
    data["fr"] = prev_fr
    data["w"] = prev_w
    data["h"] = prev_h

    for layer in data.get("layers") or []:
        if isinstance(layer, dict):
            _degrade_preview_shapes(layer.get("shapes"))
    for asset in data.get("assets") or []:
        if isinstance(asset, dict):
            for layer in asset.get("layers") or []:
                if isinstance(layer, dict):
                    _degrade_preview_shapes(layer.get("shapes"))

    layers = data.setdefault("layers", [])
    max_ind = 0
    for layer in layers:
        if isinstance(layer, dict):
            max_ind = max(max_ind, int(layer.get("ind") or 0))

    scale_ind = max_ind + 1
    for layer in layers:
        if isinstance(layer, dict) and layer.get("parent") is None:
            layer["parent"] = scale_ind

    ip = data.get("ip", 0)
    op = data.get("op", 60)
    layers.append(
        {
            "ddd": 0,
            "ind": scale_ind,
            "ty": 3,
            "nm": "_prev_scale",
            "sr": 1,
            "ip": ip,
            "op": op,
            "st": 0,
            "bm": 0,
            "ks": {
                "o": {"a": 0, "k": 100},
                "r": {"a": 0, "k": 0},
                "p": {"a": 0, "k": [0, 0, 0]},
                "a": {"a": 0, "k": [0, 0, 0]},
                "s": {"a": 0, "k": [scale_pct, scale_pct, 100]},
            },
        }
    )
    return data


def _get_referenced_asset_ids(data: dict) -> set[str]:
    used: set[str] = set()
    queue = list(data.get("layers") or [])
    asset_map = {a.get("id"): a for a in (data.get("assets") or []) if isinstance(a, dict) and a.get("id")}
    while queue:
        layer = queue.pop(0)
        if isinstance(layer, dict) and layer.get("ty") == 0:
            ref_id = layer.get("refId")
            if ref_id and ref_id not in used:
                used.add(ref_id)
                asset = asset_map.get(ref_id)
                if asset and isinstance(asset.get("layers"), list):
                    queue.extend(asset["layers"])
    return used


def _collect_scopes(data: dict) -> list[dict]:
    used_ids = _get_referenced_asset_ids(data)
    w = float(data.get("w") or 512)
    h = float(data.get("h") or 512)
    scopes = [{"id": "root", "layers": data.get("layers") or [], "w": w, "h": h, "used": True}]
    for idx, a in enumerate(data.get("assets") or []):
        if isinstance(a, dict) and isinstance(a.get("layers"), list) and a["layers"]:
            aid = a.get("id") or f"asset_{idx}"
            scopes.append(
                {
                    "id": aid,
                    "layers": a["layers"],
                    "w": float(a.get("w") or w),
                    "h": float(a.get("h") or h),
                    "used": aid in used_ids,
                }
            )
    return scopes


def _walk_shapes(items: object, fn) -> None:
    if not isinstance(items, list):
        return
    for idx, sh in enumerate(items):
        if not isinstance(sh, dict):
            continue
        fn(sh, items, idx)
        if sh.get("ty") == "gr" and isinstance(sh.get("it"), list):
            _walk_shapes(sh["it"], fn)


def _walk_all_layers(data: dict, fn) -> None:
    for layer in data.get("layers") or []:
        if isinstance(layer, dict):
            fn(layer)
    for asset in data.get("assets") or []:
        if isinstance(asset, dict):
            for layer in asset.get("layers") or []:
                if isinstance(layer, dict):
                    fn(layer)


def _apply_shape_tr(pt: list[float], tr: dict | None) -> list[float]:
    if not tr:
        return pt
    ak = (tr.get("a") or {}).get("k")
    pk = (tr.get("p") or {}).get("k")
    sk = (tr.get("s") or {}).get("k")
    rk = (tr.get("r") or {}).get("k")
    a = ak if isinstance(ak, list) and ak and isinstance(ak[0], (int, float)) else [0.0, 0.0]
    p = pk if isinstance(pk, list) and pk and isinstance(pk[0], (int, float)) else [0.0, 0.0]
    s = sk if isinstance(sk, list) and sk and isinstance(sk[0], (int, float)) else [100.0, 100.0]
    r = float(rk) if isinstance(rk, (int, float)) else 0.0
    x = (pt[0] - float(a[0])) * (float(s[0]) / 100.0)
    y = (pt[1] - float(a[1])) * (float(s[1]) / 100.0)
    if r:
        rad = math.radians(r)
        c, sn = math.cos(rad), math.sin(rad)
        x, y = x * c - y * sn, x * sn + y * c
    return [x + float(p[0]), y + float(p[1])]


def _shapes_bounding_box(items: object, tr_stack: list[dict] | None = None, ignore_top_tr: bool = False) -> list[float] | None:
    if tr_stack is None:
        tr_stack = []
    if not isinstance(items, list):
        return None
    min_x = float("inf")
    min_y = float("inf")
    max_x = float("-inf")
    max_y = float("-inf")

    def add_pt(raw_pt: object) -> None:
        nonlocal min_x, min_y, max_x, max_y
        if not isinstance(raw_pt, list) or len(raw_pt) < 2 or not isinstance(raw_pt[0], (int, float)):
            return
        pt = [float(raw_pt[0]), float(raw_pt[1])]
        for tr in reversed(tr_stack):
            pt = _apply_shape_tr(pt, tr)
        min_x = min(min_x, pt[0])
        max_x = max(max_x, pt[0])
        min_y = min(min_y, pt[1])
        max_y = max(max_y, pt[1])

    local_tr = None if ignore_top_tr else next((s for s in items if isinstance(s, dict) and s.get("ty") == "tr"), None)
    next_stack = [*tr_stack, local_tr] if local_tr else tr_stack

    for s in items:
        if not isinstance(s, dict):
            continue
        sty = s.get("ty")
        if sty == "gr":
            b = _shapes_bounding_box(s.get("it"), next_stack, False)
            if b:
                min_x = min(min_x, b[0])
                min_y = min(min_y, b[1])
                max_x = max(max_x, b[2])
                max_y = max(max_y, b[3])
        elif sty == "sh":
            k = (s.get("ks") or {}).get("k")
            pts = None
            if isinstance(k, dict):
                pts = k.get("v")
            elif isinstance(k, list) and k and isinstance(k[0], dict):
                s0 = (k[0].get("s") or [None])[0]
                if isinstance(s0, dict):
                    pts = s0.get("v")
            if isinstance(pts, list):
                for pt in pts:
                    add_pt(pt)
        elif sty in {"rc", "el"}:
            pk = (s.get("p") or {}).get("k")
            sk = (s.get("s") or {}).get("k")
            p = pk if isinstance(pk, list) and len(pk) >= 2 else [0.0, 0.0]
            sz = sk if isinstance(sk, list) and len(sk) >= 2 else [100.0, 100.0]
            add_pt([float(p[0]) - float(sz[0]) / 2.0, float(p[1]) - float(sz[1]) / 2.0])
            add_pt([float(p[0]) + float(sz[0]) / 2.0, float(p[1]) + float(sz[1]) / 2.0])

    if min_x == float("inf"):
        return None
    return [min_x, min_y, max_x, max_y]


def _analyze_shape_tree(items: object, ignore_top_tr: bool = False) -> tuple[int, str]:
    sh_count = 0
    static_sh_count = 0
    anim_sh_count = 0
    has_thick_stroke = False
    has_gradient = False
    max_scale = 100.0
    first_fill = ""

    def inspect(s: dict, _items, _idx) -> None:
        nonlocal sh_count, static_sh_count, anim_sh_count, has_thick_stroke, has_gradient, max_scale, first_fill
        sty = s.get("ty")
        if sty == "sh":
            sh_count += 1
            if (s.get("ks") or {}).get("a") == 1:
                anim_sh_count += 1
            else:
                static_sh_count += 1
        elif sty in {"st", "gs"}:
            w = s.get("w") or {}
            wk = w.get("k")
            if (isinstance(wk, (int, float)) and wk >= 6) or w.get("a") == 1:
                has_thick_stroke = True
        elif sty == "gf":
            has_gradient = True
        elif sty == "fl" and not first_fill:
            ck = (s.get("c") or {}).get("k")
            if isinstance(ck, list) and ck and isinstance(ck[0], (int, float)):
                first_fill = _rgba_to_hex(ck) or ""
        elif sty == "tr":
            sk = (s.get("s") or {}).get("k")
            if isinstance(sk, list) and sk and isinstance(sk[0], (int, float)):
                s1 = float(sk[1]) if len(sk) > 1 and isinstance(sk[1], (int, float)) else 100.0
                max_scale = max(max_scale, abs(float(sk[0])), abs(s1))

    _walk_shapes(items, inspect)

    box = _shapes_bounding_box(items, [], ignore_top_tr)
    box_w = max(1.0, box[2] - box[0]) if box else 0.0
    box_h = max(1.0, box[3] - box[1]) if box else 0.0
    aspect = (box_w / box_h) if box_h > 0 else 1.0

    score = 0
    if static_sh_count >= 3 and anim_sh_count == 0:
        score += 45
    if static_sh_count >= 4 and anim_sh_count == 0:
        score += 20
    if aspect >= 1.6 and box_w >= 40:
        score += 40
    if aspect >= 2.3 and box_w >= 60:
        score += 20
    if max_scale >= 220 and static_sh_count >= 2:
        score += 35
    if has_thick_stroke:
        score -= 30
    if has_gradient:
        score -= 25
    if anim_sh_count > 0:
        score -= 45

    fp = f"sh:{sh_count}|st:{1 if has_thick_stroke else 0}|gf:{1 if has_gradient else 0}|c:{first_fill}"
    return score, fp


def _list_candidate_targets(data: dict) -> list[dict]:
    out = []
    for scope in _collect_scopes(data):
        scope_bonus = 20 if scope["used"] else 0
        for idx, layer in enumerate(scope["layers"]):
            if not isinstance(layer, dict):
                continue
            nm = str(layer.get("nm") or "")
            ty = layer.get("ty")
            txt = ""
            if ty == 5:
                try:
                    txt = str(layer["t"]["d"]["k"][0]["s"].get("t") or "")
                except Exception:
                    txt = ""
            is_emc_text = "emc" in txt.lower()
            is_emc_name = bool(TEXT_NAME_RE.search(nm))

            if ty == 5:
                score = (200 if is_emc_text else 0) + (110 if is_emc_name else 0) + 80 + scope_bonus
                out.append(
                    {
                        "kind": "layer",
                        "scopeId": scope["id"],
                        "layerIndex": idx,
                        "path": [],
                        "score": score,
                        "fingerprint": f"T5|{txt.strip().lower()}",
                    }
                )
            elif ty == 4 and isinstance(layer.get("shapes"), list) and layer["shapes"]:
                shape_score, fp = _analyze_shape_tree(layer["shapes"], False)
                allow_shape_score = len(layer["shapes"]) == 1
                score = (110 if is_emc_name else 0) + (shape_score if allow_shape_score else 0) + 5 + scope_bonus
                out.append(
                    {
                        "kind": "layer",
                        "scopeId": scope["id"],
                        "layerIndex": idx,
                        "path": [],
                        "score": score,
                        "fingerprint": f"L4|{fp}",
                    }
                )

            if ty == 4:
                def scan_groups(items: object, path: list[int]) -> None:
                    if not isinstance(items, list):
                        return
                    for s_idx, sh in enumerate(items):
                        if not isinstance(sh, dict) or sh.get("ty") != "gr":
                            continue
                        cur_path = [*path, s_idx]
                        g_nm = str(sh.get("nm") or "")
                        it = sh.get("it") or []
                        has_geom = isinstance(it, list) and any(isinstance(x, dict) and x.get("ty") in {"sh", "rc", "el"} for x in it)
                        is_text_group = bool(re.search(r"textgroup|\bemc\b|emc", g_nm, re.IGNORECASE))
                        is_text_like = bool(re.search(r"text|txt|word|label", g_nm, re.IGNORECASE))
                        is_nested_single = len(path) == 0 and len(items) == 1
                        if not is_nested_single and (has_geom or is_text_group or is_text_like):
                            g_score, g_fp = _analyze_shape_tree(it, True)
                            score = (160 if is_text_group else 100 if is_text_like else g_score) + scope_bonus
                            out.append(
                                {
                                    "kind": "group",
                                    "scopeId": scope["id"],
                                    "layerIndex": idx,
                                    "path": cur_path,
                                    "score": score,
                                    "fingerprint": f"GR|{g_fp}",
                                }
                            )
                        scan_groups(it, cur_path)

                scan_groups(layer.get("shapes"), [])
    return out


def _find_split_emc_group(data: dict) -> dict | None:
    for scope in _collect_scopes(data):
        by_letter: dict[str, int | None] = {"e": None, "m": None, "c": None}
        for idx, layer in enumerate(scope["layers"]):
            if not isinstance(layer, dict):
                continue
            nm = str(layer.get("nm") or "").strip().lower()
            txt = ""
            if layer.get("ty") == 5:
                try:
                    txt = str(layer["t"]["d"]["k"][0]["s"].get("t") or "").strip().lower()
                except Exception:
                    txt = ""
            for ch in ("e", "m", "c"):
                if (nm == ch or txt == ch) and by_letter[ch] is None:
                    by_letter[ch] = idx
        if all(by_letter[ch] is not None for ch in ("e", "m", "c")):
            return {"scopeId": scope["id"], "indices": [by_letter["e"], by_letter["m"], by_letter["c"]]}
    return None


def _resolve_targets(data: dict) -> dict | None:
    candidates = _list_candidate_targets(data)
    sorted_c = sorted(candidates, key=lambda c: c["score"], reverse=True)
    best = sorted_c[0] if sorted_c else None
    if best and best["score"] >= 80:
        siblings = [c for c in sorted_c if c["score"] >= 80 and c["kind"] == best["kind"] and c["fingerprint"] == best["fingerprint"]]
        return {"mode": "multi", "targets": siblings or [best]}
    split = _find_split_emc_group(data)
    if split:
        return {"mode": "split", "split": split}
    if best:
        return {"mode": "multi", "targets": [best]}
    return None


def _get_group_by_path(layer: dict, path: list[int]) -> dict | None:
    cur = layer.get("shapes")
    node = None
    for idx in path:
        if not isinstance(cur, list) or idx >= len(cur):
            return None
        node = cur[idx]
        if not isinstance(node, dict):
            return None
        cur = node.get("it")
    return node


def _find_first_paint(items: object) -> tuple[dict | None, dict | None]:
    fill = None
    stroke = None

    def inspect(s: dict, _items, _idx) -> None:
        nonlocal fill, stroke
        if fill is None and s.get("ty") in {"fl", "gf"}:
            fill = copy.deepcopy(s)
        if stroke is None and s.get("ty") in {"st", "gs"}:
            stroke = copy.deepcopy(s)

    _walk_shapes(items, inspect)
    return fill, stroke


def _replace_color_prop(c: dict | None, color_map: dict[str, str]) -> None:
    if not isinstance(c, dict) or c.get("k") is None:
        return

    def apply_vec(vec: list) -> list:
        old_hex = _rgba_to_hex(vec)
        new_hex = color_map.get(old_hex) if old_hex else None
        if not new_hex or not HEX_RE.match(new_hex):
            return vec
        rgb = _hex_to_rgb01(new_hex)
        return [*rgb, vec[3]] if len(vec) >= 4 else [*rgb, 1]

    k = c["k"]
    if isinstance(k, list) and k and isinstance(k[0], (int, float)):
        c["k"] = apply_vec(k)
    elif isinstance(k, list):
        for kf in k:
            if isinstance(kf, dict):
                if isinstance(kf.get("s"), list):
                    kf["s"] = apply_vec(kf["s"])
                if isinstance(kf.get("e"), list):
                    kf["e"] = apply_vec(kf["e"])


def _fit_contours_to_box(raw_glyphs: list[GlyphContour], raw_bounds: list[float], box: list[float], text_scale: float) -> list[dict]:
    min_x, min_y, max_x, max_y = box
    box_w = max(20.0, max_x - min_x)
    box_h = max(16.0, max_y - min_y)
    cx = (min_x + max_x) / 2.0
    cy = (min_y + max_y) / 2.0

    bx1, by1, bx2, by2 = [float(x) for x in raw_bounds]
    tw = max(1.0, bx2 - bx1)
    th = max(1.0, by2 - by1)
    tcx = (bx1 + bx2) / 2.0
    tcy = (by1 + by2) / 2.0

    fit_scale = min(box_h / th, box_w / tw) * text_scale
    contours = []
    for g in raw_glyphs:
        n = min(len(g.v), len(g.i), len(g.o))
        if n < 2:
            continue
        v = [[round(cx + (float(g.v[k][0]) - tcx) * fit_scale, 2), round(cy + (float(g.v[k][1]) - tcy) * fit_scale, 2)] for k in range(n) if len(g.v[k]) >= 2]
        i_pts = [[round(float(g.i[k][0]) * fit_scale, 2), round(float(g.i[k][1]) * fit_scale, 2)] for k in range(n) if len(g.i[k]) >= 2]
        o_pts = [[round(float(g.o[k][0]) * fit_scale, 2), round(float(g.o[k][1]) * fit_scale, 2)] for k in range(n) if len(g.o[k]) >= 2]
        if len(v) == len(i_pts) == len(o_pts) and len(v) >= 2:
            contours.append({"c": bool(g.c), "v": v, "i": i_pts, "o": o_pts})
    return contours


def build_edited_lottie_server(raw_data: dict, req: StickerSetRequest) -> dict:
    data = copy.deepcopy(raw_data)
    w = float(data.get("w") or 512)
    h = float(data.get("h") or 512)
    protected_ids: set[int] = set()

    clean_map = {k.upper(): v.upper() for k, v in req.colorMap.items() if HEX_RE.match(k) and HEX_RE.match(v)}
    text_fill = req.textFill.upper() if HEX_RE.match(req.textFill) else "#FFFFFF"
    text_stroke = req.textStroke.upper() if HEX_RE.match(req.textStroke) else "#000000"
    has_text = bool(req.text.strip()) and bool(req.rawGlyphs)

    def build_text_items(box: list[float], orig_fill: dict | None, orig_stroke: dict | None, orig_tr: dict | None) -> list[dict]:
        contours = _fit_contours_to_box(req.rawGlyphs, req.rawBounds, box, req.textScale)
        fill_node = orig_fill or {"ty": "fl", "nm": "Fill", "o": {"a": 0, "k": 100}, "c": {"a": 0, "k": [1, 1, 1, 1]}, "r": 1}
        stroke_node = orig_stroke

        if req.textColorOn:
            fr, fg, fb = _hex_to_rgb01(text_fill)
            fill_node = {"ty": "fl", "nm": "Text Fill", "o": {"a": 0, "k": 100}, "c": {"a": 0, "k": [round(fr, 3), round(fg, 3), round(fb, 3), 1]}, "r": 1}
            if req.textStrokeWidth > 0:
                sr, sg, sb = _hex_to_rgb01(text_stroke)
                stroke_node = {
                    "ty": "st", "nm": "Text Stroke", "lc": 2, "lj": 2, "ml": 4,
                    "o": {"a": 0, "k": 100}, "w": {"a": 0, "k": req.textStrokeWidth},
                    "c": {"a": 0, "k": [round(sr, 3), round(sg, 3), round(sb, 3), 1]},
                }
            else:
                stroke_node = None

        tr_node = orig_tr or {
            "ty": "tr",
            "p": {"a": 0, "k": [0, 0]}, "a": {"a": 0, "k": [0, 0]},
            "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0},
            "o": {"a": 0, "k": 100}, "sk": {"a": 0, "k": 0}, "sa": {"a": 0, "k": 0},
        }
        items = [{"ty": "sh", "nm": f"Glyph {idx + 1}", "d": 1, "ks": {"a": 0, "k": c}} for idx, c in enumerate(contours)]
        items.append(fill_node)
        if stroke_node:
            items.append(stroke_node)
        items.append(tr_node)
        return items

    resolved = _resolve_targets(data)
    scopes = _collect_scopes(data)

    if resolved and resolved["mode"] == "multi":
        for target in resolved["targets"]:
            scope = next((s for s in scopes if s["id"] == target["scopeId"]), None)
            if not scope or target["layerIndex"] >= len(scope["layers"]):
                continue
            layer = scope["layers"][target["layerIndex"]]
            if target["kind"] == "group":
                grp = _get_group_by_path(layer, target["path"])
                if grp:
                    protected_ids.add(id(grp))
                    if has_text:
                        box = _shapes_bounding_box(grp.get("it"), [], True) or [-88.0, -22.0, 88.0, 22.0]
                        fill, stroke = _find_first_paint(grp.get("it"))
                        orig_tr = next((s for s in (grp.get("it") or []) if isinstance(s, dict) and s.get("ty") == "tr"), None)
                        grp["it"] = build_text_items(box, fill, stroke, orig_tr)
            elif layer.get("ty") == 5:
                protected_ids.add(id(layer))
                if has_text:
                    doc = ((layer.get("t") or {}).get("d") or {}).get("k") or [{}]
                    s0 = doc[0].get("s") or {} if doc and isinstance(doc[0], dict) else {}
                    fs = float(s0.get("s") or round(scope["h"] * 0.16))
                    est_w = max(fs * 2.5, scope["w"] * 0.65)
                    box = [-est_w / 2.0, -fs * 0.75, est_w / 2.0, fs * 0.15]
                    fc = s0.get("fc")
                    sc = s0.get("sc")
                    sw = s0.get("sw")
                    orig_fill = {"ty": "fl", "o": {"a": 0, "k": 100}, "c": {"a": 0, "k": [*fc[:3], 1]}, "r": 1} if fc else None
                    orig_stroke = {"ty": "st", "lc": 2, "lj": 2, "ml": 4, "o": {"a": 0, "k": 100}, "w": {"a": 0, "k": sw}, "c": {"a": 0, "k": [*sc[:3], 1]}} if (sc and sw) else None
                    layer["ty"] = 4
                    layer.pop("t", None)
                    layer["shapes"] = [{"ty": "gr", "nm": "Replaced Text", "it": build_text_items(box, orig_fill, orig_stroke, None)}]
                elif req.text.strip():
                    for kf in (((layer.get("t") or {}).get("d") or {}).get("k") or []):
                        if isinstance(kf, dict) and isinstance(kf.get("s"), dict):
                            kf["s"]["t"] = req.text
            elif layer.get("ty") == 4:
                protected_ids.add(id(layer))
                if has_text:
                    box = _shapes_bounding_box(layer.get("shapes")) or [-scope["w"] * 0.35, -scope["h"] * 0.15, scope["w"] * 0.35, scope["h"] * 0.15]
                    fill, stroke = _find_first_paint(layer.get("shapes"))
                    layer["shapes"] = [{"ty": "gr", "nm": "Replaced Text", "it": build_text_items(box, fill, stroke, None)}]
    elif resolved and resolved["mode"] == "split" and has_text:
        split = resolved["split"]
        scope = next((s for s in scopes if s["id"] == split["scopeId"]), None)
        if scope:
            i_e, i_m, i_c = split["indices"]
            l_m = scope["layers"][i_m]
            protected_ids.add(id(l_m))

            def pos_of(layer: dict) -> list[float]:
                pk = ((layer.get("ks") or {}).get("p") or {}).get("k")
                if isinstance(pk, list) and len(pk) >= 2 and isinstance(pk[0], (int, float)):
                    return [float(pk[0]), float(pk[1])]
                return [scope["w"] / 2.0, scope["h"] / 2.0]

            p_e, p_m, p_c = pos_of(scope["layers"][i_e]), pos_of(l_m), pos_of(scope["layers"][i_c])
            span_w = max(80.0, abs(p_c[0] - p_e[0]) * 1.45)
            local_b = _shapes_bounding_box(l_m.get("shapes")) or [-40.0, -40.0, 40.0, 40.0]
            box = [-span_w / 2.0, local_b[1], span_w / 2.0, local_b[3]]
            fill, stroke = _find_first_paint(l_m.get("shapes"))
            scope["layers"][i_e]["hd"] = True
            scope["layers"][i_c]["hd"] = True
            l_m["ty"] = 4
            l_m.pop("t", None)
            pk_m = ((l_m.get("ks") or {}).get("p") or {}).get("k")
            if isinstance(pk_m, list):
                l_m["ks"]["p"]["k"] = [(p_e[0] + p_c[0]) / 2.0, p_m[1], 0]
            l_m["shapes"] = [{"ty": "gr", "nm": "Replaced Text", "it": build_text_items(box, fill, stroke, None)}]

    def apply_to_shapes(shapes: object) -> None:
        if not isinstance(shapes, list):
            return
        for sh in shapes:
            if not isinstance(sh, dict):
                continue
            if sh.get("ty") == "gr":
                if id(sh) in protected_ids and req.textColorOn:
                    continue
                apply_to_shapes(sh.get("it"))
            elif sh.get("ty") in {"fl", "st"}:
                _replace_color_prop(sh.get("c"), clean_map)

    def apply_layer(layer: dict) -> None:
        if id(layer) in protected_ids and req.textColorOn:
            return
        apply_to_shapes(layer.get("shapes"))

    _walk_all_layers(data, apply_layer)

    if req.offsetX or req.offsetY or req.scale != 1.0 or req.rotation:
        layers = data.setdefault("layers", [])
        max_ind = max((int(layer.get("ind") or 0) for layer in layers if isinstance(layer, dict)), default=0)
        null_ind = max_ind + 1
        for layer in layers:
            if isinstance(layer, dict) and layer.get("parent") is None:
                layer["parent"] = null_ind
        layers.append(
            {
                "ddd": 0,
                "ind": null_ind,
                "ty": 3,
                "nm": "_editor_transform",
                "sr": 1,
                "ip": data.get("ip", 0),
                "op": data.get("op", 180),
                "st": 0,
                "bm": 0,
                "ks": {
                    "o": {"a": 0, "k": 100},
                    "r": {"a": 0, "k": req.rotation},
                    "p": {"a": 0, "k": [w / 2.0 + req.offsetX, h / 2.0 + req.offsetY, 0]},
                    "a": {"a": 0, "k": [w / 2.0, h / 2.0, 0]},
                    "s": {"a": 0, "k": [req.scale * 100.0, req.scale * 100.0, 100]},
                },
            }
        )

    data["tgs"] = 1
    return data


# ---------------- КАНАЛ, FILE_ID И КЭШ ШАБЛОНОВ ----------------
async def resolve_channel() -> dict | None:
    global resolved_channel_id, resolved_channel_username
    if not CHANNEL_ID:
        return None
    try:
        chat = await tg("getChat", json={"chat_id": CHANNEL_ID})
        resolved_channel_id = str(chat["id"])
        uname = chat.get("username")
        resolved_channel_username = uname.lower() if uname else None
        return chat
    except Exception as e:
        print("resolve_channel warning:", scrub(str(e)))
        if CHANNEL_ID.lstrip("-").isdigit():
            resolved_channel_id = CHANNEL_ID
        return None


def matches_channel(chat: dict | None) -> bool:
    if not CHANNEL_ID or not chat:
        return False
    cid = str(chat.get("id", ""))
    if resolved_channel_id and cid == resolved_channel_id:
        return True
    if cid == CHANNEL_ID:
        return True
    uname = (chat.get("username") or "").lower()
    if resolved_channel_username and uname == resolved_channel_username:
        return True
    if CHANNEL_ID.startswith("@") and uname == CHANNEL_ID[1:].lower():
        return True
    return False


def verify_init_data(init_data: str | None) -> dict:
    if not init_data:
        raise HTTPException(401, "Требуется запуск внутри Telegram")

    pairs = parse_qsl(init_data, keep_blank_values=True)
    data = dict(pairs)
    received_hash = data.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Отсутствует подпись")

    auth_date_raw = data.get("auth_date", "")
    if not auth_date_raw.isdigit():
        raise HTTPException(401, "Некорректный auth_date")
    age = int(time.time()) - int(auth_date_raw)
    if age < -60 or age > INIT_DATA_TTL_SEC:
        raise HTTPException(401, "Сессия устарела, переоткройте приложение")

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_hash, received_hash):
        raise HTTPException(401, "Недействительная подпись Telegram")

    try:
        user = json.loads(data["user"])
        uid = int(user["id"])
    except Exception:
        raise HTTPException(401, "Некорректные данные пользователя")

    if ALLOWED_USER_IDS and uid not in ALLOWED_USER_IDS:
        raise HTTPException(403, "Доступ ограничен")

    return user


def validate_lottie_dict(obj: object) -> dict:
    if not isinstance(obj, dict) or not isinstance(obj.get("layers"), list):
        raise ValueError("Файл не является корректной Lottie-анимацией")
    return obj


def _read_zip_entry_limited(zf: zipfile.ZipFile, name: str, max_bytes: int) -> bytes:
    with zf.open(name) as fp:
        data = fp.read(max_bytes + 1)
    if len(data) > max_bytes:
        raise ValueError("Файл внутри архива превышает лимит распаковки")
    return data


def _loads_lottie_json_bytes(raw_bytes: bytes) -> dict:
    try:
        obj = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError) as e:
        raise ValueError("Некорректный JSON Lottie-файла") from e
    return validate_lottie_dict(obj)


def unpack_to_lottie_json(raw: bytes, filename: str) -> dict:
    if raw[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
                unpacked = gz.read(MAX_CHANNEL_UNPACKED_BYTES + 1)
        except (OSError, EOFError) as e:
            raise ValueError("Повреждённый .tgs файл") from e
        if len(unpacked) > MAX_CHANNEL_UNPACKED_BYTES:
            raise ValueError("Распакованный .tgs слишком велик")
        return _loads_lottie_json_bytes(unpacked)

    if raw[:2] == b"PK":
        try:
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                total = sum(info.file_size for info in zf.infolist())
                if total > MAX_CHANNEL_UNPACKED_BYTES:
                    raise ValueError("Архив .lottie превышает лимит распаковки")
                target = None
                if "manifest.json" in zf.namelist():
                    try:
                        manifest_raw = _read_zip_entry_limited(zf, "manifest.json", 256 * 1024)
                        manifest = json.loads(manifest_raw.decode("utf-8"))
                        anim_id = (manifest.get("animations") or [{}])[0].get("id")
                        for cand in (f"animations/{anim_id}.json", f"a/{anim_id}.json"):
                            if anim_id and cand in zf.namelist():
                                target = cand
                                break
                    except Exception:
                        pass
                if not target:
                    target = next((n for n in zf.namelist() if n.endswith(".json") and not n.endswith("manifest.json")), None)
                if not target:
                    raise ValueError("В .lottie не найден JSON")
                return _loads_lottie_json_bytes(_read_zip_entry_limited(zf, target, MAX_CHANNEL_UNPACKED_BYTES))
        except zipfile.BadZipFile as e:
            raise ValueError("Повреждённый .lottie архив") from e

    if len(raw) > MAX_CHANNEL_UNPACKED_BYTES:
        raise ValueError("JSON слишком велик")
    return _loads_lottie_json_bytes(raw)


def normalize_category(raw: str) -> str:
    low = (raw or "").strip().lower()
    if not low:
        return ""
    if "цвет" in low or low in {"color", "colored"}:
        return "colored"
    if "монохром" in low or low in {"mono", "monochrome", "bw"}:
        return "monochrome"
    return ""


def parse_channel_caption(caption: str, fallback_id: str, fallback_name: str) -> tuple[str, str, str]:
    lines = [ln.strip() for ln in (caption or "").splitlines() if ln.strip()]
    if len(lines) >= 2 and ITEM_ID_RE.match(lines[0]):
        cat = normalize_category(lines[1])
        return lines[0], cat, (lines[0] if UUID_RE.match(lines[0]) else fallback_name)
    if len(lines) == 1:
        cat = normalize_category(lines[0])
        if cat:
            return fallback_id, cat, fallback_name
        if UUID_RE.match(lines[0]):
            return lines[0], "", lines[0]
        return fallback_id, "", lines[0]
    return fallback_id, "", fallback_name


def read_index() -> list[dict]:
    if not INDEX_FILE.exists():
        return []
    try:
        data = json.loads(INDEX_FILE.read_text("utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def write_index_atomic(items: list[dict]) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmp = INDEX_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False), "utf-8")
    os.replace(tmp, INDEX_FILE)


def item_sort_key(item: dict) -> tuple[int, int]:
    mid = item.get("messageId")
    if isinstance(mid, int):
        return (2, mid)
    iid = str(item.get("id", ""))
    if iid.startswith("msg_") and iid[4:].isdigit():
        return (1, int(iid[4:]))
    if iid.startswith("adm_") and iid[4:].isdigit():
        return (1, int(iid[4:]))
    return (0, int(item.get("updatedAt") or 0))


def prune_disk_cache(max_bytes: int = MAX_DISK_CACHE_BYTES) -> None:
    if max_bytes <= 0 or not ITEMS_DIR.is_dir():
        return
    entries: list[tuple[float, str, int]] = []
    total = 0
    for item_path in ITEMS_DIR.glob("*.json"):
        if not item_path.is_file():
            continue
        prev_path = PREVIEWS_DIR / item_path.name
        size = item_path.stat().st_size + (prev_path.stat().st_size if prev_path.is_file() else 0)
        mtime = item_path.stat().st_mtime
        entries.append((mtime, item_path.name, size))
        total += size
    if total <= max_bytes:
        return
    entries.sort(key=lambda x: x[0])
    for _mtime, fname, size in entries:
        if total <= max_bytes:
            break
        for folder in (ITEMS_DIR, PREVIEWS_DIR):
            p = folder / fname
            if p.is_file():
                p.unlink(missing_ok=True)
        total -= size


async def write_local_template_files(
    item_id: str,
    name: str,
    lottie_obj: dict,
    *,
    category: str = "",
    message_id: int | None = None,
) -> None:
    async with lottie_cpu_sem:
        preview_obj, item_raw, prev_raw = await asyncio.to_thread(
            lambda: (
                make_preview_lottie(lottie_obj),
                json.dumps(lottie_obj, separators=(",", ":")),
                None,
            )
        )
        prev_raw = await asyncio.to_thread(json.dumps, preview_obj, separators=(",", ":"))

    async with catalog_lock:
        def _write_sync():
            ITEMS_DIR.mkdir(parents=True, exist_ok=True)
            PREVIEWS_DIR.mkdir(parents=True, exist_ok=True)

            item_path = (ITEMS_DIR / f"{item_id}.json").resolve()
            prev_path = (PREVIEWS_DIR / f"{item_id}.json").resolve()
            if item_path.parent != ITEMS_DIR.resolve() or prev_path.parent != PREVIEWS_DIR.resolve():
                return

            tmp_item = item_path.with_suffix(".tmp")
            tmp_item.write_text(item_raw, "utf-8")
            os.replace(tmp_item, item_path)

            tmp_prev = prev_path.with_suffix(".tmp")
            tmp_prev.write_text(prev_raw, "utf-8")
            os.replace(tmp_prev, prev_path)

            items = [x for x in read_index() if x.get("id") != item_id]
            entry = {
                "id": item_id,
                "name": name[:80],
                "category": category,
                "w": lottie_obj.get("w", 512),
                "h": lottie_obj.get("h", 512),
                "updatedAt": int(time.time()),
            }
            if message_id is not None:
                entry["messageId"] = message_id
            items.insert(0, entry)
            items.sort(key=item_sort_key, reverse=True)
            write_index_atomic(items)
            prune_disk_cache()

        await asyncio.to_thread(_write_sync)


async def save_template_to_cache(
    item_id: str,
    name: str,
    lottie_obj: dict,
    *,
    file_id: str | None = None,
    file_unique_id: str | None = None,
    kind: str = "document",
    category: str = "",
    message_id: int | None = None,
) -> None:
    if not ITEM_ID_RE.match(item_id):
        return
    await write_local_template_files(item_id, name, lottie_obj, category=category, message_id=message_id)
    if file_id and SUPABASE_ENABLED:
        await sb_upsert_template({
            "id": item_id,
            "file_id": file_id,
            "file_unique_id": file_unique_id,
            "kind": kind,
            "category": category,
            "name": name[:80],
            "message_id": message_id,
            "w": int(lottie_obj.get("w") or 512),
            "h": int(lottie_obj.get("h") or 512),
            "updated_at": int(time.time()),
        })


async def remove_template_from_cache(item_id: str) -> bool:
    if not ITEM_ID_RE.match(item_id):
        return False
    removed = False
    async with catalog_lock:
        items = read_index()
        new_items = [x for x in items if x.get("id") != item_id]
        if len(new_items) != len(items):
            write_index_atomic(new_items)
            removed = True
        for folder in (ITEMS_DIR, PREVIEWS_DIR):
            p = (folder / f"{item_id}.json").resolve()
            if p.parent == folder.resolve() and p.exists():
                p.unlink()
    if SUPABASE_ENABLED:
        try:
            await sb_delete_template(item_id)
            removed = True
        except Exception as e:
            print("Supabase delete template error:", scrub(str(e)))
    return removed


async def ensure_template_cached(item_id: str, row_hint: dict | None = None) -> Path | None:
    if not ITEM_ID_RE.match(item_id):
        return None
    item_path = (ITEMS_DIR / f"{item_id}.json").resolve()
    prev_path = (PREVIEWS_DIR / f"{item_id}.json").resolve()
    if item_path.is_file() and prev_path.is_file():
        return item_path

    lock = hydrate_locks[item_id]
    try:
        async with lock:
            if item_path.is_file() and prev_path.is_file():
                return item_path

            if item_path.is_file() and not prev_path.is_file():
                def _regen_preview():
                    PREVIEWS_DIR.mkdir(parents=True, exist_ok=True)
                    orig_data = json.loads(item_path.read_text("utf-8"))
                    prev_data = make_preview_lottie(orig_data)
                    tmp_prev = prev_path.with_suffix(".tmp")
                    tmp_prev.write_text(json.dumps(prev_data, separators=(",", ":")), "utf-8")
                    os.replace(tmp_prev, prev_path)

                async with lottie_cpu_sem:
                    await asyncio.to_thread(_regen_preview)
                return item_path

            if not SUPABASE_ENABLED:
                return None

            row = row_hint or await sb_get_template(item_id)
            if not row or not row.get("file_id"):
                return None

            file_info = await tg_retry("getFile", json={"file_id": row["file_id"]})
            raw = await download_tg_file(file_info["file_path"])
            lottie_obj = await asyncio.to_thread(unpack_to_lottie_json, raw, row.get("name") or f"{item_id}.tgs")
            await write_local_template_files(
                item_id,
                row.get("name") or item_id,
                lottie_obj,
                category=row.get("category") or "",
                message_id=row.get("message_id"),
            )
            return item_path if item_path.is_file() else None
    finally:
        if len(hydrate_locks) > 512:
            for k in list(hydrate_locks.keys()):
                if not hydrate_locks[k].locked():
                    hydrate_locks.pop(k, None)


async def hydrate_missing_files_from_supabase(rows: list[dict]) -> None:
    sem = asyncio.Semaphore(4)

    async def worker(row: dict) -> None:
        async with sem:
            try:
                await ensure_template_cached(row["id"], row_hint=row)
            except Exception as e:
                print(f"Hydrate skip {row.get('id')}:", scrub(str(e)))

    await asyncio.gather(*(worker(r) for r in rows), return_exceptions=True)


async def restore_catalog_from_supabase() -> list[dict]:
    global hydrate_task
    if not SUPABASE_ENABLED:
        return read_index()
    try:
        rows = await sb_list_templates()
    except Exception as e:
        print("Supabase list templates error:", scrub(str(e)))
        return read_index()

    if not rows:
        return read_index()

    items = [
        {
            "id": r["id"],
            "name": (r.get("name") or r["id"])[:80],
            "category": r.get("category") or "",
            "w": r.get("w") or 512,
            "h": r.get("h") or 512,
            "updatedAt": r.get("updated_at") or int(time.time()),
            **({"messageId": r["message_id"]} if isinstance(r.get("message_id"), int) else {}),
        }
        for r in rows
        if ITEM_ID_RE.match(str(r.get("id") or ""))
    ]
    items.sort(key=item_sort_key, reverse=True)
    async with catalog_lock:
        write_index_atomic(items)

    missing = [
        r for r in rows
        if ITEM_ID_RE.match(str(r.get("id") or ""))
        and not ((ITEMS_DIR / f"{r['id']}.json").is_file() and (PREVIEWS_DIR / f"{r['id']}.json").is_file())
    ]
    if missing and (not hydrate_task or hydrate_task.done()):
        hydrate_task = asyncio.create_task(hydrate_missing_files_from_supabase(missing))
    return items


def seed_initial_cache() -> None:
    if read_index() or not SEED_DIR.is_dir():
        return
    ITEMS_DIR.mkdir(parents=True, exist_ok=True)
    PREVIEWS_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for p in sorted(SEED_DIR.iterdir()):
        if p.suffix.lower() not in {".json", ".tgs", ".lottie"} or not p.is_file():
            continue
        try:
            lottie_obj = unpack_to_lottie_json(p.read_bytes(), p.name)
            item_id = "seed_" + re.sub(r"[^a-zA-Z0-9_-]", "_", p.stem)[:48]
            (ITEMS_DIR / f"{item_id}.json").write_text(json.dumps(lottie_obj, separators=(",", ":")), "utf-8")
            (PREVIEWS_DIR / f"{item_id}.json").write_text(json.dumps(make_preview_lottie(lottie_obj), separators=(",", ":")), "utf-8")
            items.append({"id": item_id, "name": p.name, "category": "", "w": lottie_obj.get("w", 512), "h": lottie_obj.get("h", 512), "updatedAt": int(time.time())})
        except Exception as e:
            print(f"Seed skip {p.name}:", scrub(str(e)))
    if items:
        write_index_atomic(items)


async def ingest_message(msg: dict, fallback_id: str) -> str | None:
    caption = (msg.get("caption") or "").strip()
    if caption.lower() == "#delete":
        return None

    msg_id = int(msg["message_id"]) if str(msg.get("message_id", "")).isdigit() else None

    doc = msg.get("document")
    if doc:
        fname = (doc.get("file_name") or "").strip()
        mime = (doc.get("mime_type") or "").lower()
        is_supported_ext = fname.lower().endswith((".json", ".tgs", ".lottie"))
        is_tgs_mime = mime in {"application/x-tgsticker", "application/gzip"}
        if not is_supported_ext and not is_tgs_mime:
            return None
        if (doc.get("file_size") or 0) > MAX_CHANNEL_FILE_BYTES:
            return None

        item_id, category, title = parse_channel_caption(caption, fallback_id, fname or f"Стикер {fallback_id}")
        file_info = await tg_retry("getFile", json={"file_id": doc["file_id"]})
        raw = await download_tg_file(file_info["file_path"])
        lottie_obj = await asyncio.to_thread(unpack_to_lottie_json, raw, fname or f"{item_id}.tgs")
        await save_template_to_cache(
            item_id,
            title,
            lottie_obj,
            file_id=doc["file_id"],
            file_unique_id=doc.get("file_unique_id"),
            kind="document",
            category=category,
            message_id=msg_id,
        )
        return item_id

    sticker = msg.get("sticker")
    if sticker and sticker.get("is_animated"):
        if (sticker.get("file_size") or 0) > MAX_CHANNEL_FILE_BYTES:
            return None
        fname = f"{sticker.get('set_name') or 'sticker'}_{fallback_id}.tgs"
        item_id, category, title = parse_channel_caption(caption, fallback_id, (sticker.get("emoji") or "") or fname)
        file_info = await tg_retry("getFile", json={"file_id": sticker["file_id"]})
        raw = await download_tg_file(file_info["file_path"])
        lottie_obj = await asyncio.to_thread(unpack_to_lottie_json, raw, fname)
        await save_template_to_cache(
            item_id,
            title,
            lottie_obj,
            file_id=sticker["file_id"],
            file_unique_id=sticker.get("file_unique_id"),
            kind="sticker",
            category=category,
            message_id=msg_id,
        )
        return item_id

    return None


async def probe_max_channel_message_id(channel_ref: str) -> tuple[int, bool]:
    try:
        probe = await tg_retry(
            "sendMessage",
            json={"chat_id": channel_ref, "text": ".", "disable_notification": True},
        )
        mid = int(probe["message_id"])
        mark_ignored_channel_msg(mid)
        try:
            await tg_retry("deleteMessage", json={"chat_id": channel_ref, "message_id": mid})
        except Exception as e:
            print("Probe delete warning:", scrub(str(e)))
        return max(0, mid - 1), True
    except Exception as e:
        print("Channel max_id probe fallback:", scrub(str(e)))
        return 120, False


async def sync_channel_history(force: bool = False) -> int:
    global last_sync_ts
    if not CHANNEL_ID:
        return 0

    async with sync_lock:
        now = time.monotonic()
        if not force and INDEX_FILE.exists() and read_index():
            return len(read_index())
        if not force and (now - last_sync_ts) < 5.0 and INDEX_FILE.exists():
            return len(read_index())
        last_sync_ts = now

        if SUPABASE_ENABLED and not force:
            restored = await restore_catalog_from_supabase()
            if restored:
                return len(restored)

        chat = await resolve_channel()
        channel_ref = resolved_channel_id or CHANNEL_ID
        existing_ids: set[str] = set()
        existing_mids: set[int] = set()
        for x in read_index():
            if x.get("id"):
                existing_ids.add(x["id"])
            if isinstance(x.get("messageId"), int):
                existing_mids.add(x["messageId"])

        if SUPABASE_ENABLED:
            try:
                sb_rows = await sb_list_templates()
                for r in sb_rows:
                    if r.get("id"):
                        existing_ids.add(r["id"])
                    if isinstance(r.get("message_id"), int):
                        existing_mids.add(r["message_id"])
            except Exception:
                pass
        added = 0

        if chat and chat.get("pinned_message"):
            pm = chat["pinned_message"]
            pmid = int(pm["message_id"])
            pid = f"msg_{pmid}"
            if pmid not in existing_mids and pid not in existing_ids:
                try:
                    saved = await ingest_message(pm, pid)
                    if saved:
                        existing_ids.add(saved)
                        existing_mids.add(pmid)
                        added += 1
                except Exception as e:
                    print("Pinned ingest error:", scrub(str(e)))

        max_id, exact = await probe_max_channel_message_id(channel_ref)
        if max_id <= 0:
            if not INDEX_FILE.exists():
                write_index_atomic(read_index())
            return added

        sinks: list[str] = []
        if SYNC_CHAT_ID:
            sinks.append(SYNC_CHAT_ID)
        for uid in sorted(ADMIN_IDS):
            sinks.append(str(uid))
        sinks.append(channel_ref)

        sink_idx = 0
        id_iter = range(max_id, max(0, max_id - MAX_SYNC_MESSAGES), -1) if exact else range(1, max_id + 1)

        misses_after_hit = 0
        for mid in id_iter:
            item_id = f"msg_{mid}"
            if mid in existing_mids or item_id in existing_ids:
                misses_after_hit = 0
                continue

            fwd = None
            while sink_idx < len(sinks):
                sink = sinks[sink_idx]
                try:
                    fwd = await tg_retry(
                        "forwardMessage",
                        json={
                            "chat_id": sink,
                            "from_chat_id": channel_ref,
                            "message_id": mid,
                            "disable_notification": True,
                        },
                    )
                    if sink == channel_ref:
                        mark_ignored_channel_msg(int(fwd["message_id"]))
                    break
                except TelegramAPIError as e:
                    desc = str(e).lower()
                    if any(k in desc for k in ("message to forward not found", "message_id_invalid", "protected")):
                        fwd = None
                        break
                    if any(k in desc for k in ("chat not found", "bot was blocked", "forbidden", "not enough rights")):
                        sink_idx += 1
                        continue
                    print("Sync forward warning:", scrub(str(e)))
                    fwd = None
                    break

            if fwd:
                try:
                    saved = await ingest_message(fwd, item_id)
                    if saved:
                        existing_ids.add(saved)
                        existing_mids.add(mid)
                        added += 1
                    misses_after_hit = 0
                except Exception as e:
                    print(f"Sync ingest {item_id} error:", scrub(str(e)))
                finally:
                    try:
                        await tg_retry("deleteMessage", json={"chat_id": sinks[sink_idx], "message_id": fwd["message_id"]})
                    except Exception:
                        pass
            else:
                if not exact and added > 0:
                    misses_after_hit += 1
                    if misses_after_hit >= 35:
                        break
                elif not exact and added == 0 and mid >= 60:
                    break

            await asyncio.sleep(0.08)

        if not INDEX_FILE.exists():
            write_index_atomic(read_index())
        print(f"Channel sync finished: added={added}, total={len(read_index())}")
        return added


def start_background_sync(force: bool = False) -> asyncio.Task | None:
    global sync_task
    if not CHANNEL_ID:
        return None
    if sync_task and not sync_task.done():
        return sync_task
    sync_task = asyncio.create_task(sync_channel_history(force=force))
    return sync_task


# ---------------- АДМИНСКИЙ ПОТОК /addstickers И /pushchannel ----------------
def _session_category_markup(session_id: str) -> dict:
    return {
        "inline_keyboard": [
            [
                {"text": "Цветные", "callback_data": f"addcat:{session_id}:colored"},
                {"text": "Монохром", "callback_data": f"addcat:{session_id}:monochrome"},
            ],
            [
                {"text": "Отмена", "callback_data": f"addcat:{session_id}:cancel"},
            ],
        ]
    }


async def _send_category_prompt_delayed(user_id: int, chat_id: int, session_id: str, delay: float) -> None:
    try:
        await asyncio.sleep(delay)
        sess = admin_add_sessions.get(user_id)
        if not sess or sess.get("id") != session_id or not sess["items"]:
            return
        count = len(sess["items"])
        text = f"Получено стикеров: {count}. Выберите категорию:"
        markup = _session_category_markup(session_id)
        prompt_id = sess.get("prompt_msg_id")
        if prompt_id:
            try:
                await tg(
                    "editMessageText",
                    json={"chat_id": chat_id, "message_id": prompt_id, "text": text, "reply_markup": markup},
                )
                return
            except Exception:
                pass
        sent = await tg("sendMessage", json={"chat_id": chat_id, "text": text, "reply_markup": markup})
        sess["prompt_msg_id"] = sent["message_id"]
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print("Category prompt error:", scrub(str(e)))


def _schedule_category_prompt(user_id: int, chat_id: int, sess: dict, delay: float = 0.85) -> None:
    old_task = sess.get("timer_task")
    if old_task and not old_task.done():
        old_task.cancel()
    sess["timer_task"] = asyncio.create_task(_send_category_prompt_delayed(user_id, chat_id, sess["id"], delay))


def _extract_admin_zip_sync(raw_zip: bytes) -> list[dict]:
    out: list[dict] = []
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        entries = [
            n for n in sorted(zf.namelist())
            if not n.endswith("/") and not n.endswith("manifest.json") and n.lower().endswith((".json", ".tgs", ".lottie"))
        ]
        if len(entries) > MAX_ADMIN_ZIP_FILES:
            raise ValueError(f"В архиве слишком много файлов (макс. {MAX_ADMIN_ZIP_FILES})")
        for name in entries:
            raw = _read_zip_entry_limited(zf, name, MAX_CHANNEL_UNPACKED_BYTES)
            lottie_obj = unpack_to_lottie_json(raw, name)
            out.append({"lottie": lottie_obj, "name": Path(name).name})
    return out


async def _collect_admin_message_into_session(msg: dict, sess: dict) -> int:
    added = 0
    doc = msg.get("document")
    if doc:
        fname = (doc.get("file_name") or "").strip()
        mime = (doc.get("mime_type") or "").lower()
        if fname.lower().endswith(".zip"):
            if (doc.get("file_size") or 0) > MAX_ADMIN_ZIP_BYTES:
                raise ValueError("ZIP-архив превышает 15 МБ")
            file_info = await tg_retry("getFile", json={"file_id": doc["file_id"]})
            raw_zip = await download_tg_file(file_info["file_path"], max_bytes=MAX_ADMIN_ZIP_BYTES)
            extracted = await asyncio.to_thread(_extract_admin_zip_sync, raw_zip)
            sess["items"].extend(extracted)
            return len(extracted)

        is_supported = fname.lower().endswith((".json", ".tgs", ".lottie")) or mime in {"application/x-tgsticker", "application/gzip"}
        if is_supported:
            file_info = await tg_retry("getFile", json={"file_id": doc["file_id"]})
            raw = await download_tg_file(file_info["file_path"])
            lottie_obj = await asyncio.to_thread(unpack_to_lottie_json, raw, fname or "sticker.tgs")
            sess["items"].append({"lottie": lottie_obj, "name": fname or "sticker.tgs"})
            return 1

    sticker = msg.get("sticker")
    if sticker:
        if not sticker.get("is_animated"):
            raise ValueError("Поддерживаются только анимированные стикеры (.tgs / Lottie)")
        file_info = await tg_retry("getFile", json={"file_id": sticker["file_id"]})
        raw = await download_tg_file(file_info["file_path"])
        lottie_obj = await asyncio.to_thread(unpack_to_lottie_json, raw, "sticker.tgs")
        sess["items"].append({"lottie": lottie_obj, "name": sticker.get("emoji") or "sticker.tgs"})
        return 1

    text = (msg.get("text") or "").strip()
    m = STICKERSET_LINK_RE.search(text)
    if m:
        pack_name = m.group(1)
        sset = await tg("getStickerSet", json={"name": pack_name})
        for st in sset.get("stickers") or []:
            if not st.get("is_animated"):
                continue
            file_info = await tg_retry("getFile", json={"file_id": st["file_id"]})
            raw = await download_tg_file(file_info["file_path"])
            lottie_obj = await asyncio.to_thread(unpack_to_lottie_json, raw, f"{pack_name}.tgs")
            sess["items"].append({"lottie": lottie_obj, "name": st.get("emoji") or pack_name})
            added += 1
            await asyncio.sleep(0.05)
        if added == 0:
            raise ValueError("В этом наборе нет анимированных (.tgs) стикеров")
        return added

    return 0


def _pack_as_channel_document(item_uuid: str, lottie_obj: dict) -> tuple[str, bytes, str]:
    json_bytes = json.dumps(lottie_obj, separators=(",", ":")).encode("utf-8")
    if len(json_bytes) <= MAX_CHANNEL_FILE_BYTES:
        return f"{item_uuid}.json", json_bytes, "application/json"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps({"animations": [{"id": "anim"}]}))
        zf.writestr("animations/anim.json", json_bytes)
    return f"{item_uuid}.lottie", buf.getvalue(), "application/zip"


async def _publish_session_to_channel(user_id: int, chat_id: int, message_id: int, sess: dict, category: str) -> None:
    if not CHANNEL_ID:
        await tg("editMessageText", json={"chat_id": chat_id, "message_id": message_id, "text": "CHANNEL_ID не задан в настройках сервера."})
        return

    await resolve_channel()
    channel_ref = resolved_channel_id or CHANNEL_ID
    cat_label = CATEGORIES[category]
    items = sess["items"]

    try:
        await tg("editMessageText", json={"chat_id": chat_id, "message_id": message_id, "text": f"Отправка в канал: 0 / {len(items)} ({cat_label})…"})
    except Exception:
        pass

    sent_count = 0
    saved_count = 0
    last_error = ""

    for idx, entry in enumerate(items, start=1):
        item_uuid = str(uuid.uuid4())
        caption = f"{item_uuid}\n{cat_label}"
        lottie_obj = entry["lottie"]
        fname, payload_bytes, mime = _pack_as_channel_document(item_uuid, lottie_obj)

        try:
            sent_msg = await tg_retry(
                "sendDocument",
                data={
                    "chat_id": channel_ref,
                    "caption": caption,
                    "disable_content_type_detection": "true",
                },
                files={"document": (fname, payload_bytes, mime)},
            )
            mid = int(sent_msg["message_id"])
            mark_ignored_channel_msg(mid)
            sent_count += 1

            media = sent_msg.get("document") or sent_msg.get("sticker") or {}
            file_id = media.get("file_id")
            if not file_id:
                raise RuntimeError("Telegram не вернул file_id после отправки файла")
            kind = "document" if sent_msg.get("document") else "sticker"

            await save_template_to_cache(
                item_uuid,
                item_uuid,
                lottie_obj,
                file_id=file_id,
                file_unique_id=media.get("file_unique_id"),
                kind=kind,
                category=category,
                message_id=mid,
            )
            if entry.get("replace_id"):
                await remove_template_from_cache(entry["replace_id"])
            saved_count += 1
        except Exception as e:
            last_error = scrub(str(e))
            print(f"Publish item {idx} error:", last_error)
        await asyncio.sleep(0.35)

    summary = f"Готово. Отправлено в канал: {sent_count} из {len(items)} ({cat_label})."
    if SUPABASE_ENABLED:
        summary += f"\nСохранено в Supabase: {saved_count}."
    else:
        summary += f"\nSupabase отключён (URL={bool(SUPABASE_URL)}, KEY={bool(SUPABASE_KEY)})."
    if last_error:
        summary += f"\nОшибка: {last_error[:300]}"

    try:
        await tg(
            "editMessageText",
            json={
                "chat_id": chat_id,
                "message_id": message_id,
                "text": summary,
            },
        )
    except Exception:
        pass


# ---------------- ТЕЛЕГРАМ-ОБНОВЛЕНИЯ И ПЛАТЕЖИ ----------------
async def handle_update(upd: dict) -> None:
    pre = upd.get("pre_checkout_query")
    if pre:
        qid = pre["id"]
        uid = int((pre.get("from") or {}).get("id", 0))
        payload = pre.get("invoice_payload", "")
        currency = pre.get("currency", "")
        total = int(pre.get("total_amount") or 0)
        ok = False
        err_msg = "Счёт устарел или недействителен"
        try:
            ok = await db_check_pre_checkout(payload, uid, currency, total)
        except Exception as e:
            print("db_check_pre_checkout error:", scrub(str(e)))
            ok = False
            err_msg = "Временная ошибка проверки счёта, попробуйте ещё раз"
        try:
            if ok:
                await tg("answerPreCheckoutQuery", json={"pre_checkout_query_id": qid, "ok": True})
            else:
                await tg(
                    "answerPreCheckoutQuery",
                    json={"pre_checkout_query_id": qid, "ok": False, "error_message": err_msg},
                )
        except Exception as e:
            print("answerPreCheckoutQuery error:", scrub(str(e)))
        return

    cq = upd.get("callback_query")
    if cq:
        cq_id = cq["id"]
        uid = int((cq.get("from") or {}).get("id", 0))
        data_str = str(cq.get("data") or "")
        cq_msg = cq.get("message") or {}
        cq_chat_id = (cq_msg.get("chat") or {}).get("id")
        cq_msg_id = cq_msg.get("message_id")

        if data_str.startswith("addcat:"):
            parts = data_str.split(":", 2)
            if len(parts) == 3 and uid in ADMIN_IDS:
                _, session_id, action = parts
                sess = admin_add_sessions.get(uid)
                if not sess or sess.get("id") != session_id:
                    await tg("answerCallbackQuery", json={"callback_query_id": cq_id, "text": "Сессия уже завершена"})
                    return
                timer_task = sess.get("timer_task")
                if timer_task and not timer_task.done():
                    timer_task.cancel()

                if action == "cancel":
                    admin_add_sessions.pop(uid, None)
                    await tg("answerCallbackQuery", json={"callback_query_id": cq_id, "text": "Отменено"})
                    if cq_chat_id and cq_msg_id:
                        await tg("editMessageText", json={"chat_id": cq_chat_id, "message_id": cq_msg_id, "text": "Добавление отменено."})
                    return

                if action in CATEGORIES:
                    admin_add_sessions.pop(uid, None)
                    await tg("answerCallbackQuery", json={"callback_query_id": cq_id, "text": f"Категория: {CATEGORIES[action]}"})
                    if cq_chat_id and cq_msg_id:
                        asyncio.create_task(_publish_session_to_channel(uid, cq_chat_id, cq_msg_id, sess, action))
                    return

        try:
            await tg("answerCallbackQuery", json={"callback_query_id": cq_id})
        except Exception:
            pass
        return

    post = upd.get("channel_post") or upd.get("edited_channel_post")
    if post and matches_channel(post.get("chat")):
        mid = int(post["message_id"])
        if mid in ignored_channel_msg_ids:
            ignored_channel_msg_ids.pop(mid, None)
            return
        fwd_chat = post.get("forward_from_chat") or {}
        if str(fwd_chat.get("id", "")) == str(post.get("chat", {}).get("id", "")):
            return

        fallback_id = f"msg_{mid}"
        caption = (post.get("caption") or "").strip()
        if caption.lower() == "#delete":
            await remove_template_from_cache(fallback_id)
            return
        try:
            await ingest_message(post, fallback_id)
        except Exception as e:
            print("Channel ingest error:", scrub(str(e)))
        return

    msg = upd.get("message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    user_id = int((msg.get("from") or {}).get("id", 0))
    text = (msg.get("text") or "").strip()

    sp = msg.get("successful_payment")
    if sp:
        payload = sp.get("invoice_payload", "")
        charge_id = sp.get("telegram_payment_charge_id", "")
        currency = sp.get("currency", "")
        total = int(sp.get("total_amount") or 0)
        credited = await db_mark_invoice_paid(payload, user_id, currency, total, charge_id)
        if credited:
            try:
                await tg(
                    "sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": f"Оплата {total} ⭐ зачислена. Доступен 1 новый стикерпак любого размера.",
                    },
                )
            except Exception as e:
                print("Payment receipt send error:", scrub(str(e)))
        return

    if user_id in ADMIN_IDS and text == "/dbtest":
        key_kind = "sb_secret" if SUPABASE_KEY.startswith("sb_secret_") else "sb_publishable" if SUPABASE_KEY.startswith("sb_publishable_") else "jwt" if SUPABASE_KEY.startswith("eyJ") else "none"
        info = f"SUPABASE_ENABLED={SUPABASE_ENABLED}\nURL={SUPABASE_URL or '—'}\nKEY={key_kind}"
        if SUPABASE_ENABLED:
            try:
                rows = await sb_list_templates()
                info += f"\nЗаписей в stixy_templates: {len(rows)}"
            except Exception as e:
                info += f"\nОшибка запроса: {scrub(str(e))[:250]}"
        await tg("sendMessage", json={"chat_id": chat_id, "text": info})
        return

    if user_id in ADMIN_IDS and text == "/addstickers":
        old = admin_add_sessions.pop(user_id, None)
        if old and old.get("timer_task") and not old["timer_task"].done():
            old["timer_task"].cancel()
        admin_add_sessions[user_id] = {
            "id": uuid.uuid4().hex[:10],
            "items": [],
            "prompt_msg_id": None,
            "timer_task": None,
        }
        await tg(
            "sendMessage",
            json={
                "chat_id": chat_id,
                "text": "Отправьте 1 стикер или пачку стикеров (.tgs, .json, .lottie, .zip или ссылку t.me/addstickers/...).\nДля отмены — /cancel",
            },
        )
        return

    if user_id in ADMIN_IDS and text == "/pushchannel":
        old = admin_add_sessions.pop(user_id, None)
        if old and old.get("timer_task") and not old["timer_task"].done():
            old["timer_task"].cancel()

        adm_ids: list[str] = []
        seen: set[str] = set()
        if SUPABASE_ENABLED:
            try:
                for r in await sb_list_templates():
                    rid = str(r.get("id") or "")
                    if rid.startswith("adm_") and rid not in seen:
                        seen.add(rid)
                        adm_ids.append(rid)
            except Exception:
                pass
        for x in read_index():
            xid = str(x.get("id") or "")
            if xid.startswith("adm_") and xid not in seen:
                seen.add(xid)
                adm_ids.append(xid)

        if not adm_ids:
            await tg("sendMessage", json={"chat_id": chat_id, "text": "Нет стикеров (adm_*), ожидающих отправки в канал."})
            return

        sess = {
            "id": uuid.uuid4().hex[:10],
            "items": [],
            "prompt_msg_id": None,
            "timer_task": None,
        }
        for aid in adm_ids:
            try:
                p = await ensure_template_cached(aid)
                if p and p.is_file():
                    lottie_obj = json.loads(p.read_text("utf-8"))
                    sess["items"].append({"lottie": lottie_obj, "name": aid, "replace_id": aid})
            except Exception as e:
                print(f"pushchannel load {aid} error:", scrub(str(e)))

        if not sess["items"]:
            await tg("sendMessage", json={"chat_id": chat_id, "text": "Не удалось загрузить ни одного adm_* файла."})
            return

        admin_add_sessions[user_id] = sess
        sent = await tg(
            "sendMessage",
            json={
                "chat_id": chat_id,
                "text": f"Найдено неотправленных стикеров: {len(sess['items'])}. Выберите категорию для публикации в канал:",
                "reply_markup": _session_category_markup(sess["id"]),
            },
        )
        sess["prompt_msg_id"] = sent["message_id"]
        return

    if user_id in ADMIN_IDS and text == "/cancel":
        old = admin_add_sessions.pop(user_id, None)
        if old and old.get("timer_task") and not old["timer_task"].done():
            old["timer_task"].cancel()
        await tg("sendMessage", json={"chat_id": chat_id, "text": "Отменено." if old else "Нет активной загрузки."})
        return

    # Админ может отправлять файлы/стикеры как после /addstickers, так и напрямую в бота
    if user_id in ADMIN_IDS and (user_id in admin_add_sessions or msg.get("document") or msg.get("sticker")):
        created_implicitly = False
        sess = admin_add_sessions.get(user_id)
        if not sess:
            sess = {
                "id": uuid.uuid4().hex[:10],
                "items": [],
                "prompt_msg_id": None,
                "timer_task": None,
            }
            admin_add_sessions[user_id] = sess
            created_implicitly = True
        try:
            count_added = await _collect_admin_message_into_session(msg, sess)
            if count_added > 0:
                delay = 0.9 if msg.get("media_group_id") else 0.7
                _schedule_category_prompt(user_id, chat_id, sess, delay=delay)
                return
            if created_implicitly and not sess["items"]:
                admin_add_sessions.pop(user_id, None)
                await tg("sendMessage", json={"chat_id": chat_id, "text": "Формат не поддерживается. Отправьте .tgs, .json, .lottie или .zip."})
                return
        except Exception as e:
            if created_implicitly and not sess["items"]:
                admin_add_sessions.pop(user_id, None)
            await tg("sendMessage", json={"chat_id": chat_id, "text": f"Ошибка чтения: {scrub(str(e))[:200]}"})
            return

    if user_id in ADMIN_IDS and text == "/sync":
        await tg("sendMessage", json={"chat_id": chat_id, "text": "Синхронизация каталога с каналом запущена в фоне…"})

        async def _run_sync_notify() -> None:
            try:
                added = await sync_channel_history(force=True)
                await tg("sendMessage", json={"chat_id": chat_id, "text": f"Готово. Новых: {added}, всего: {len(read_index())}"})
            except Exception as e:
                await tg("sendMessage", json={"chat_id": chat_id, "text": f"Ошибка синхронизации: {scrub(str(e))[:200]}"})

        asyncio.create_task(_run_sync_notify())
        return

    if user_id in ADMIN_IDS and text == "/reload":
        restored = await restore_catalog_from_supabase()
        await tg("sendMessage", json={"chat_id": chat_id, "text": f"Обновлено из Supabase: {len(restored)} шаблонов"})
        return

    if user_id in ADMIN_IDS and text.startswith("/grant"):
        parts = text.split()
        target_uid = int(parts[1]) if len(parts) > 1 and parts[1].lstrip("-").isdigit() else user_id
        amount = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else 1
        new_bal = await db_grant_credits(target_uid, amount)
        await tg("sendMessage", json={"chat_id": chat_id, "text": f"Пользователю {target_uid} начислено: {amount}. Баланс паков: {new_bal}"})
        return

    if user_id in ADMIN_IDS and text.startswith("/del "):
        target_id = text.split(maxsplit=1)[1].strip()
        ok = await remove_template_from_cache(target_id)
        await tg("sendMessage", json={"chat_id": chat_id, "text": "Удалено" if ok else "Не найдено"})
        return

    if text.startswith("/start"):
        if WEBAPP_URL:
            await tg(
                "sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": f"Создавайте анимированные стикеры и эмодзи в Stixy. Новый пак любого размера — {PACK_PRICE_STARS} ⭐, пополнение уже созданного пака бесплатно.",
                    "reply_markup": {
                        "inline_keyboard": [[{
                            "text": "Открыть Stixy",
                            "web_app": {"url": WEBAPP_URL},
                        }]]
                    },
                },
            )
        else:
            await tg("sendMessage", json={"chat_id": chat_id, "text": "Укажите WEBAPP_URL в настройках сервера."})


def _is_priority_payment_update(upd: dict) -> bool:
    if upd.get("pre_checkout_query"):
        return True
    msg = upd.get("message")
    return bool(isinstance(msg, dict) and msg.get("successful_payment"))


def dispatch_updates_batch(
    updates: list[dict],
    bg_sem: asyncio.Semaphore,
    active_tasks: set[asyncio.Task],
) -> int:
    max_offset = 0
    ordered = sorted(updates, key=lambda u: 0 if _is_priority_payment_update(u) else 1)

    async def _run_update(upd: dict, use_sem: bool) -> None:
        try:
            if use_sem:
                async with bg_sem:
                    await handle_update(upd)
            else:
                await handle_update(upd)
        except asyncio.CancelledError:
            raise
        except Exception as e:
            print("Update handler error:", scrub(str(e)))

    for upd in updates:
        uid = int(upd.get("update_id") or 0)
        if uid + 1 > max_offset:
            max_offset = uid + 1

    for upd in ordered:
        is_prio = _is_priority_payment_update(upd)
        t = asyncio.create_task(_run_update(upd, not is_prio))
        active_tasks.add(t)
        t.add_done_callback(active_tasks.discard)

    return max_offset


async def polling_loop() -> None:
    offset = 0
    conflict_streak = 0
    bg_sem = asyncio.Semaphore(6)
    active_tasks: set[asyncio.Task] = set()
    try:
        await tg("deleteWebhook", json={"drop_pending_updates": False})
        await resolve_channel()
        if WEBAPP_URL:
            await tg(
                "setChatMenuButton",
                json={
                    "menu_button": {
                        "type": "web_app",
                        "text": "Каталог",
                        "web_app": {"url": WEBAPP_URL},
                    }
                },
            )
        restored = await restore_catalog_from_supabase()
        if not restored and CHANNEL_ID and not read_index():
            start_background_sync(force=False)
    except Exception as e:
        print("Bot init warning:", scrub(str(e)))

    try:
        while True:
            try:
                updates = await tg(
                    "getUpdates",
                    json={
                        "offset": offset,
                        "timeout": 25,
                        "allowed_updates": [
                            "message",
                            "channel_post",
                            "edited_channel_post",
                            "pre_checkout_query",
                            "callback_query",
                        ],
                    },
                    timeout=35.0,
                )
                conflict_streak = 0
                if isinstance(updates, list) and updates:
                    offset = max(offset, dispatch_updates_batch(updates, bg_sem, active_tasks))
            except asyncio.CancelledError:
                break
            except TelegramAPIError as e:
                if e.error_code == 409:
                    conflict_streak += 1
                    delay = min(60.0, 2.0 * (2 ** min(conflict_streak - 1, 5)))
                    print(f"Polling 409 conflict (streak={conflict_streak}), backing off {delay}s")
                    await asyncio.sleep(delay)
                else:
                    print("Polling TG error:", scrub(str(e)))
                    await asyncio.sleep(3)
            except Exception as e:
                print("Polling error:", scrub(str(e)))
                await asyncio.sleep(3)
    finally:
        for t in list(active_tasks):
            if not t.done():
                t.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global http_client
    validate_storage_config()
    print(f"Stixy startup: supabase={SUPABASE_ENABLED}, channel={bool(CHANNEL_ID)}, cache={CACHE_DIR}")
    if not SUPABASE_ENABLED:
        init_db()
    seed_initial_cache()
    http_client = httpx.AsyncClient(timeout=30.0)
    task = asyncio.create_task(polling_loop())
    reconcile_task = asyncio.create_task(reconciliation_loop())
    try:
        yield
    finally:
        for bg in (sync_task, hydrate_task, reconcile_task):
            if bg and not bg.done():
                bg.cancel()
                await asyncio.gather(bg, return_exceptions=True)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await http_client.aclose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' https://telegram.org; "
        "style-src 'self' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com; "
        "connect-src 'self'; "
        "img-src 'self' data: blob:; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "form-action 'self'; "
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org;"
    )
    return response


def find_svg_file(filename: str) -> Path | None:
    target = filename.lower()
    search_roots = [STYLES_DIR, BASE_DIR, Path.cwd(), BASE_DIR / "assets"]
    for root in search_roots:
        if not root.is_dir():
            continue
        for p in root.iterdir():
            if p.is_file() and p.name.lower() == target:
                return p
    return None


def _svg_response(filename: str) -> Response:
    found = find_svg_file(filename)
    if found:
        return FileResponse(found, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=3600"})
    fallback = FALLBACK_SVGS.get(filename.lower())
    if fallback:
        return Response(content=fallback, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=300"})
    raise HTTPException(404, "SVG not found")


STYLE_MEDIA_TYPES = {
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
}


@app.get("/styles/{asset_path:path}")
async def get_style_asset(asset_path: str):
    if "/" not in asset_path and asset_path.lower().endswith(".svg"):
        return _svg_response(asset_path)
    styles_root = STYLES_DIR.resolve()
    file_path = (styles_root / asset_path).resolve()
    ext = file_path.suffix.lower()
    if not file_path.is_relative_to(styles_root) or not file_path.is_file() or ext not in STYLE_MEDIA_TYPES:
        raise HTTPException(404, "Not found")
    headers = {"Cache-Control": "public, max-age=86400"} if ext in {".woff", ".woff2", ".ttf"} else None
    return FileResponse(file_path, media_type=STYLE_MEDIA_TYPES[ext], headers=headers)


@app.get("/logo.svg")
async def get_logo():
    return _svg_response("logo.svg")


@app.get("/favicon.ico")
async def get_favicon():
    return Response(status_code=204)


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/billing")
async def get_billing(x_telegram_init_data: str | None = Header(default=None)):
    user = verify_init_data(x_telegram_init_data)
    uid = int(user["id"])
    check_rate_limit(f"bill:{uid}", limit=60, window_sec=60)
    credits, packs = await db_get_user_state(uid)
    return {"ok": True, "price": PACK_PRICE_STARS, "credits": credits, "packs": packs}


@app.get("/api/catalog")
async def get_catalog(x_telegram_init_data: str | None = Header(default=None)):
    user = verify_init_data(x_telegram_init_data)
    check_rate_limit(f"cat:{user['id']}", limit=40, window_sec=60)

    items = read_index()
    if not items and SUPABASE_ENABLED:
        items = await restore_catalog_from_supabase()

    cache_missing = not INDEX_FILE.exists() or not items
    if cache_missing and CHANNEL_ID:
        already_running = bool(sync_task and not sync_task.done())
        if not INDEX_FILE.exists() or (not already_running and (time.monotonic() - last_sync_ts) > 15.0):
            start_background_sync(force=not INDEX_FILE.exists())

    syncing = bool(sync_task and not sync_task.done())
    return {"ok": True, "items": items, "syncing": syncing}


@app.get("/api/catalog/{item_id}")
async def get_catalog_item_preview(item_id: str, x_telegram_init_data: str | None = Header(default=None)):
    user = verify_init_data(x_telegram_init_data)
    check_rate_limit(f"item:{user['id']}", limit=120, window_sec=60)
    if not ITEM_ID_RE.match(item_id):
        raise HTTPException(400, "Некорректный идентификатор шаблона")

    prev_path = (PREVIEWS_DIR / f"{item_id}.json").resolve()
    if prev_path.parent != PREVIEWS_DIR.resolve():
        raise HTTPException(400, "Некорректный путь")

    if not prev_path.is_file():
        await ensure_template_cached(item_id)

    if not prev_path.is_file():
        raise HTTPException(404, "Шаблон не найден")

    return FileResponse(
        prev_path,
        media_type="application/json",
        headers={"Cache-Control": "private, max-age=3600"},
    )


def _safe_tg_pack_error(err: Exception, *, is_paid_pack: bool = False) -> str:
    if isinstance(err, TelegramAPIError):
        msg = str(err).upper()
        if "STICKERSET_INVALID" in msg or "PEER_ID_INVALID" in msg:
            return "Это короткое имя уже занято — выберите другое"
        if "STICKERS_TOO_MUCH" in msg:
            return "В этом наборе достигнут лимит стикеров"
        if "STICKER_PNG_DIMENSIONS" in msg or "STICKER_TGS_NOTGS" in msg:
            return "Шаблон не соответствует требованиям Telegram"
        return "Ошибка Telegram API при сохранении набора"
    return "Внутренняя ошибка сервера при сохранении набора"


def build_tgs_bytes_sync(orig_path: Path, req: StickerSetRequest) -> bytes:
    orig_json = json.loads(orig_path.read_text("utf-8"))
    edited_json = build_edited_lottie_server(orig_json, req)
    return gzip.compress(json.dumps(edited_json, separators=(",", ":")).encode("utf-8"), compresslevel=9)


@app.post("/api/sticker-set")
async def sticker_set(
    req: StickerSetRequest,
    x_telegram_init_data: str | None = Header(default=None),
):
    user = verify_init_data(x_telegram_init_data)
    uid = int(user["id"])
    check_rate_limit(f"pack:{uid}", limit=15, window_sec=60)

    if not ITEM_ID_RE.match(req.itemId):
        return {"ok": False, "error": "Некорректный шаблон"}
    orig_path = await ensure_template_cached(req.itemId)
    if not orig_path or not orig_path.is_file():
        return {"ok": False, "error": "Шаблон не найден на сервере"}

    raw_name = "".join(c for c in req.packName.strip() if c.isalnum() or c == "_")
    if not re.match(r"^[a-zA-Z][a-zA-Z0-9_]{2,63}$", raw_name):
        return {"ok": False, "error": "Имя набора: от 3 символов латиницы, цифр или _"}

    bot_name = await get_bot_username()
    suffix = f"_by_{bot_name}"
    short_name = raw_name if raw_name.lower().endswith(suffix.lower()) else f"{raw_name}{suffix}"
    if len(short_name) > 64:
        max_len = max(3, 64 - len(suffix))
        return {"ok": False, "error": f"Имя набора слишком длинное (макс. {max_len} символов)"}
    clean_title = req.packTitle.strip()[:64] or "Мои стикеры"
    clean_emoji = (req.emoji.strip() or "✨")[:8]
    pack_type = "emoji" if req.packType == "emoji" else "sticker"

    try:
        async with lottie_cpu_sem:
            tgs_bytes = await asyncio.to_thread(build_tgs_bytes_sync, orig_path, req)
    except Exception as e:
        print("Server Lottie build error:", scrub(str(e)))
        return {"ok": False, "error": "Не удалось собрать стикер"}

    if len(tgs_bytes) > MAX_TGS_BYTES:
        return {"ok": False, "error": f"Размер .tgs {(len(tgs_bytes) / 1024):.1f} КБ превышает лимит 64 КБ — сократите текст или цвета"}

    repo = get_billing_repo()
    try:
        res = await repo.reserve_pack_credit(uid, short_name, clean_title, pack_type)
    except Exception as e:
        print("reserve_pack_credit error:", scrub(str(e)))
        return {"ok": False, "error": "Временная ошибка базы данных, попробуйте позже"}
    if res.get("conflict"):
        return {"ok": False, "error": "Создание этого пака уже выполняется, подождите"}

    if not res.get("ok"):
        _, packs = await repo.get_user_state(uid)
        try:
            invoice_url = await create_stars_invoice_link(uid, clean_title)
            return {
                "ok": False,
                "payment_required": True,
                "price": PACK_PRICE_STARS,
                "invoice_url": invoice_url,
                "credits": int(res.get("credits") or 0),
                "packs": packs,
            }
        except Exception as e:
            print("create_stars_invoice_link error:", scrub(str(e)))
            return {"ok": False, "error": "Не удалось выставить счёт. Попробуйте позже"}

    sticker_meta = {
        "sticker": "attach://sticker_file",
        "format": "animated",
        "emoji_list": [clean_emoji],
    }

    if res.get("is_paid"):
        try:
            await tg(
                "addStickerToSet",
                data={"user_id": str(uid), "name": short_name, "sticker": json.dumps(sticker_meta)},
                files={"sticker_file": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")},
            )
            credits, packs = await repo.get_user_state(uid)
            return {
                "ok": True,
                "created": False,
                "url": f"https://t.me/addstickers/{short_name}",
                "credits": credits,
                "packs": packs,
            }
        except Exception as e:
            if "STICKERSET_INVALID" not in str(e):
                print("addStickerToSet error:", scrub(str(e)))
                return {"ok": False, "error": _safe_tg_pack_error(e, is_paid_pack=True)}
            try:
                data = {
                    "user_id": str(uid),
                    "name": short_name,
                    "title": clean_title,
                    "stickers": json.dumps([sticker_meta]),
                }
                if pack_type == "emoji":
                    data["sticker_type"] = "custom_emoji"
                await tg(
                    "createNewStickerSet",
                    data=data,
                    files={"sticker_file": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")},
                )
                credits, packs = await repo.get_user_state(uid)
                return {
                    "ok": True,
                    "created": True,
                    "url": f"https://t.me/addstickers/{short_name}",
                    "credits": credits,
                    "packs": packs,
                }
            except Exception as e2:
                print("createNewStickerSet recreate error:", scrub(str(e2)))
                return {"ok": False, "error": _safe_tg_pack_error(e2, is_paid_pack=True)}

    reservation_id = str(res["reservation_id"])
    pack_exists = False
    prev_count = 0
    try:
        sset = await tg("getStickerSet", json={"name": short_name})
        pack_exists = True
        prev_count = len((sset or {}).get("stickers") or []) if isinstance(sset, dict) else 0
    except TelegramAPIError as e:
        if "STICKERSET_INVALID" not in str(e):
            print("getStickerSet error:", scrub(str(e)))
            await repo.refund_pack_reservation(reservation_id, uid)
            return {"ok": False, "error": _safe_tg_pack_error(e)}
    except Exception as e:
        print("getStickerSet unexpected error:", scrub(str(e)))
        await repo.refund_pack_reservation(reservation_id, uid)
        return {"ok": False, "error": _safe_tg_pack_error(e)}

    created = False
    try:
        if pack_exists:
            await tg(
                "addStickerToSet",
                data={"user_id": str(uid), "name": short_name, "sticker": json.dumps(sticker_meta)},
                files={"sticker_file": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")},
            )
        else:
            data = {
                "user_id": str(uid),
                "name": short_name,
                "title": clean_title,
                "stickers": json.dumps([sticker_meta]),
            }
            if pack_type == "emoji":
                data["sticker_type"] = "custom_emoji"
            await tg(
                "createNewStickerSet",
                data=data,
                files={"sticker_file": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")},
            )
            created = True
    except Exception as e:
        print("StickerSet TG mutation error:", scrub(str(e)))
        err_upper = str(e).upper()
        if pack_exists and ("STICKERSET_INVALID" in err_upper or "PEER_ID_INVALID" in err_upper):
            await repo.refund_pack_reservation(reservation_id, uid)
            return {"ok": False, "error": "Это короткое имя уже занято — выберите другое"}
        try:
            sset_after = await tg("getStickerSet", json={"name": short_name})
            after_count = len((sset_after or {}).get("stickers") or []) if isinstance(sset_after, dict) else 0
            if (not pack_exists) or (after_count > prev_count):
                new_credits = await repo.commit_pack_reservation(reservation_id, uid, short_name, clean_title, pack_type)
                _, packs = await repo.get_user_state(uid)
                return {
                    "ok": True,
                    "created": not pack_exists,
                    "url": f"https://t.me/addstickers/{short_name}",
                    "credits": new_credits,
                    "packs": packs,
                }
            await repo.refund_pack_reservation(reservation_id, uid)
            return {"ok": False, "error": _safe_tg_pack_error(e)}
        except TelegramAPIError as e_chk:
            if "STICKERSET_INVALID" in str(e_chk).upper():
                await repo.refund_pack_reservation(reservation_id, uid)
                return {"ok": False, "error": _safe_tg_pack_error(e)}
            return {"ok": False, "error": "Связь с Telegram прервалась — проверяем статус набора, попробуйте через минуту"}
        except Exception:
            return {"ok": False, "error": "Связь с Telegram прервалась — проверяем статус набора, попробуйте через минуту"}

    new_credits = await repo.commit_pack_reservation(reservation_id, uid, short_name, clean_title, pack_type)
    _, packs = await repo.get_user_state(uid)

    return {
        "ok": True,
        "created": created,
        "url": f"https://t.me/addstickers/{short_name}",
        "credits": new_credits,
        "packs": packs,
    }


@app.get("/")
async def index_page():
    index_path = BASE_DIR / "index.html"
    if not index_path.is_file():
        raise HTTPException(404, "Not found")
    return FileResponse(index_path, media_type="text/html")


if (BASE_DIR / "js").is_dir():
    app.mount("/js", StaticFiles(directory=str(BASE_DIR / "js")), name="js")