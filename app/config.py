import logging
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
STYLES_DIR = BASE_DIR / "styles"

MAX_TGS_BYTES = 65_536
MAX_CHANNEL_FILE_BYTES = 2 * 1024 * 1024
MAX_ADMIN_ZIP_BYTES = 15 * 1024 * 1024
MAX_ADMIN_ZIP_FILES = 200
MAX_CHANNEL_UNPACKED_BYTES = 4 * 1024 * 1024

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


def resolve_supabase_key() -> str:
    for env_name in ("SUPABASE_SECRET_KEY", "SUPABASE_SERVICE_ROLE_KEY", "SUPABASE_KEY"):
        val = os.getenv(env_name, "").strip()
        if val and not val.startswith("sb_publishable_"):
            return val
    return ""


def _default_cache_dir() -> str:
    if os.path.isdir("/data") and os.access("/data", os.W_OK):
        return "/data/tg_cache"
    if os.name != "nt":
        return "/tmp/stixy_cache"
    return str(Path(tempfile.gettempdir()) / "stixy_cache")


@dataclass
class Settings:
    bot_token: str
    channel_id: str
    sync_chat_id: str
    render_proxy_url: str
    proxy_secret: str
    space_host: str
    webapp_url: str
    init_data_ttl_sec: int
    pack_price_stars: int
    reservation_ttl_sec: int
    allow_sqlite_fallback: bool
    supabase_url: str
    supabase_key: str
    admin_ids: set[int]
    allowed_user_ids: set[int]
    cache_dir: Path
    max_disk_cache_bytes: int
    max_sync_messages: int
    app_env: str
    seed_dir: Path = field(default_factory=lambda: BASE_DIR / "seed")

    @property
    def supabase_enabled(self) -> bool:
        return bool(self.supabase_url and self.supabase_key)

    @property
    def tg_api(self) -> str:
        return f"{self.render_proxy_url}/bot{self.bot_token}"

    @property
    def tg_file(self) -> str:
        return f"{self.render_proxy_url}/file/bot{self.bot_token}"

    @property
    def items_dir(self) -> Path:
        return self.cache_dir / "items"

    @property
    def previews_dir(self) -> Path:
        return self.cache_dir / "previews_v2"

    @property
    def index_file(self) -> Path:
        return self.cache_dir / "index.json"

    @property
    def db_file(self) -> Path:
        return self.cache_dir / "stixy.db"


def load_settings() -> Settings:
    bot_token = os.environ["BOT_TOKEN"]
    space_host = os.getenv("SPACE_HOST", "")
    webapp_url = os.getenv("WEBAPP_URL") or (f"https://{space_host}" if space_host else "")
    supabase_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    if supabase_url and not supabase_url.startswith(("http://", "https://")):
        supabase_url = "https://" + supabase_url

    return Settings(
        bot_token=bot_token,
        channel_id=str(os.environ.get("CHANNEL_ID", "")).strip(),
        sync_chat_id=str(os.environ.get("SYNC_CHAT_ID", "")).strip(),
        render_proxy_url=os.getenv("RENDER_PROXY_URL", "https://api.telegram.org").rstrip("/"),
        proxy_secret=os.getenv("PROXY_SECRET", ""),
        space_host=space_host,
        webapp_url=webapp_url,
        init_data_ttl_sec=int(os.getenv("INIT_DATA_TTL_SEC", "7200")),
        pack_price_stars=int(os.getenv("PACK_PRICE_STARS", "25")),
        reservation_ttl_sec=int(os.getenv("RESERVATION_TTL_SEC", "120")),
        allow_sqlite_fallback=os.getenv("ALLOW_SQLITE_FALLBACK", "").strip().lower() in {"1", "true", "yes"},
        supabase_url=supabase_url,
        supabase_key=resolve_supabase_key(),
        admin_ids={int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()},
        allowed_user_ids={int(x) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip().isdigit()},
        cache_dir=Path(os.getenv("CACHE_DIR", _default_cache_dir())).resolve(),
        max_disk_cache_bytes=int(os.getenv("MAX_DISK_CACHE_BYTES", str(200 * 1024 * 1024))),
        max_sync_messages=int(os.getenv("MAX_SYNC_MESSAGES", "250")),
        app_env=os.getenv("ENV", "").strip().lower(),
    )


settings = load_settings()


def setup_logging() -> logging.Logger:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    return logging.getLogger("stixy")


logger = setup_logging()


def scrub(msg: str) -> str:
    out = msg
    for secret in (settings.bot_token, settings.supabase_key, settings.proxy_secret):
        if secret:
            out = out.replace(secret, "[REDACTED]")
    return out
