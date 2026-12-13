import asyncio

import httpx

from app.config import MAX_CHANNEL_FILE_BYTES, logger, scrub, settings
from app.models import TelegramAPIError

http_client: httpx.AsyncClient | None = None
bot_username_cache: str | None = None


def proxy_headers() -> dict[str, str]:
    return {"X-Proxy-Secret": settings.proxy_secret} if settings.proxy_secret else {}


def _require_client() -> httpx.AsyncClient:
    if http_client is None:
        raise RuntimeError("HTTP client is not initialized")
    return http_client


async def tg(method: str, **kwargs) -> dict | str | bool:
    client = _require_client()
    headers = {**proxy_headers(), **kwargs.pop("headers", {})}
    try:
        r = await client.post(f"{settings.tg_api}/{method}", headers=headers, **kwargs)
        data = r.json()
    except Exception as e:
        logger.warning("TG request failed (%s): %s", method, scrub(str(e)))
        raise TelegramAPIError("Ошибка связи с Telegram API") from e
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
    client = _require_client()
    clean_path = file_path.lstrip("/")
    async with client.stream("GET", f"{settings.tg_file}/{clean_path}", headers=proxy_headers()) as r:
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
