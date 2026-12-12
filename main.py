import asyncio
import gzip
import hashlib
import hmac
import io
import json
import os
import re
import time
import zipfile
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, Request, Response, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

BASE_DIR = Path(__file__).resolve().parent

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = str(os.environ.get("CHANNEL_ID", "")).strip()
SYNC_CHAT_ID = str(os.environ.get("SYNC_CHAT_ID", "")).strip()
RENDER_PROXY_URL = os.getenv("RENDER_PROXY_URL", "https://api.telegram.org").rstrip("/")
PROXY_SECRET = os.getenv("PROXY_SECRET", "")
SPACE_HOST = os.getenv("SPACE_HOST", "")
WEBAPP_URL = os.getenv("WEBAPP_URL") or (f"https://{SPACE_HOST}" if SPACE_HOST else "")
INIT_DATA_TTL_SEC = int(os.getenv("INIT_DATA_TTL_SEC", "7200"))

ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
ALLOWED_USER_IDS = {int(x) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip().isdigit()}

DEFAULT_CACHE = "/data/tg_cache" if os.path.isdir("/data") and os.access("/data", os.W_OK) else str(BASE_DIR / "cache")
CACHE_DIR = Path(os.getenv("CACHE_DIR", DEFAULT_CACHE)).resolve()
ITEMS_DIR = CACHE_DIR / "items"
INDEX_FILE = CACHE_DIR / "index.json"
SEED_DIR = BASE_DIR / "seed"

MAX_TGS_BYTES = 65_536
MAX_UNPACKED_TGS_BYTES = 1_048_576
MAX_CHANNEL_FILE_BYTES = 2 * 1024 * 1024
MAX_CHANNEL_UNPACKED_BYTES = 4 * 1024 * 1024
MAX_SYNC_MESSAGES = int(os.getenv("MAX_SYNC_MESSAGES", "250"))
ITEM_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

FALLBACK_LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 185 44" fill="none">
  <path d="M3.5 15.5Q9.5 11.5 15.5 12.5" stroke="#FFFFFF" stroke-width="4" stroke-linecap="round"/>
  <path d="M34.2 4.5L35.1 9.3L39.7 11L35.4 13.3L35.2 18.2L31.7 14.8L27 16.1L29.1 11.7L26.4 7.7L31.2 8.3Z" fill="#FFFFFF" stroke="#FFFFFF" stroke-width="1.6" stroke-linejoin="round"/>
  <path d="M7.5 25.8Q22 21.5 36.2 20.2C37.5 32.5 29.8 39.5 21 39.8C12.2 40 7.2 33.5 7.5 25.8Z" stroke="#FFFFFF" stroke-width="3.6" stroke-linecap="round" stroke-linejoin="round"/>
  <text x="52" y="31" fill="#FFFFFF" font-family="Unbounded, Arial, sans-serif" font-size="25" font-weight="600" letter-spacing="-0.5">Stixy</text>
</svg>"""

TG_API = f"{RENDER_PROXY_URL}/bot{BOT_TOKEN}"
TG_FILE = f"{RENDER_PROXY_URL}/file/bot{BOT_TOKEN}"

http_client: httpx.AsyncClient | None = None
bot_username_cache: str | None = None
resolved_channel_id: str | None = None
resolved_channel_username: str | None = None
catalog_lock = asyncio.Lock()
sync_lock = asyncio.Lock()
sync_task: asyncio.Task | None = None
last_sync_ts: float = 0.0
ignored_channel_msg_ids: set[int] = set()
rate_buckets: dict[str, deque[float]] = defaultdict(deque)


class TelegramAPIError(RuntimeError):
    def __init__(self, message: str, error_code: int | None = None, retry_after: int | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.retry_after = retry_after


def scrub(msg: str) -> str:
    return msg.replace(BOT_TOKEN, "[REDACTED]") if BOT_TOKEN else msg


def check_rate_limit(bucket_key: str, limit: int, window_sec: int = 60) -> None:
    now = time.monotonic()
    q = rate_buckets[bucket_key]
    while q and now - q[0] > window_sec:
        q.popleft()
    if len(q) >= limit:
        raise HTTPException(429, "Слишком много запросов, подождите минуту")
    q.append(now)


def proxy_headers() -> dict[str, str]:
    return {"X-Proxy-Secret": PROXY_SECRET} if PROXY_SECRET else {}


async def tg(method: str, **kwargs) -> dict:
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


async def tg_retry(method: str, **kwargs) -> dict:
    for attempt in range(4):
        try:
            return await tg(method, **kwargs)
        except TelegramAPIError as e:
            if e.error_code == 429 and e.retry_after and attempt < 3:
                await asyncio.sleep(min(float(e.retry_after) + 0.5, 30.0))
                continue
            raise
    raise TelegramAPIError("Превышен лимит попыток Telegram API")


async def download_tg_file(file_path: str) -> bytes:
    assert http_client is not None
    clean_path = file_path.lstrip("/")
    async with http_client.stream("GET", f"{TG_FILE}/{clean_path}", headers=proxy_headers()) as r:
        if r.status_code != 200:
            raise RuntimeError("Не удалось скачать файл из канала")
        chunks = bytearray()
        async for chunk in r.aiter_bytes():
            chunks.extend(chunk)
            if len(chunks) > MAX_CHANNEL_FILE_BYTES:
                raise RuntimeError("Файл в канале превышает лимит 2 МБ")
        return bytes(chunks)


async def get_bot_username() -> str:
    global bot_username_cache
    if not bot_username_cache:
        me = await tg("getMe")
        bot_username_cache = me["username"]
    return bot_username_cache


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


def unpack_to_lottie_json(raw: bytes, filename: str) -> dict:
    if raw[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            unpacked = gz.read(MAX_CHANNEL_UNPACKED_BYTES + 1)
        if len(unpacked) > MAX_CHANNEL_UNPACKED_BYTES:
            raise ValueError("Распакованный .tgs слишком велик")
        return validate_lottie_dict(json.loads(unpacked.decode("utf-8")))

    if raw[:2] == b"PK":
        with zipfile.ZipFile(io.BytesIO(raw)) as zf:
            total = sum(info.file_size for info in zf.infolist())
            if total > MAX_CHANNEL_UNPACKED_BYTES:
                raise ValueError("Архив .lottie превышает лимит распаковки")
            target = None
            if "manifest.json" in zf.namelist():
                try:
                    manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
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
            return validate_lottie_dict(json.loads(zf.read(target).decode("utf-8")))

    if len(raw) > MAX_CHANNEL_UNPACKED_BYTES:
        raise ValueError("JSON слишком велик")
    return validate_lottie_dict(json.loads(raw.decode("utf-8")))


async def read_limited_tgs(upload: UploadFile) -> bytes:
    raw = await upload.read(MAX_TGS_BYTES + 1)
    if not raw:
        raise HTTPException(400, "Пустой файл")
    if len(raw) > MAX_TGS_BYTES:
        raise HTTPException(400, "Размер .tgs превышает 64 КБ")
    if raw[:2] != b"\x1f\x8b":
        raise HTTPException(400, "Файл не является сжатым .tgs")
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            unpacked = gz.read(MAX_UNPACKED_TGS_BYTES + 1)
        if len(unpacked) > MAX_UNPACKED_TGS_BYTES:
            raise HTTPException(400, "Слишком большой размер после распаковки")
        validate_lottie_dict(json.loads(unpacked.decode("utf-8")))
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "Повреждённый формат .tgs")
    return raw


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
    iid = str(item.get("id", ""))
    if iid.startswith("msg_") and iid[4:].isdigit():
        return (1, int(iid[4:]))
    if iid.startswith("adm_") and iid[4:].isdigit():
        return (2, int(iid[4:]))
    return (0, int(item.get("updatedAt") or 0))


async def save_template_to_cache(item_id: str, name: str, lottie_obj: dict) -> None:
    if not ITEM_ID_RE.match(item_id):
        return
    async with catalog_lock:
        ITEMS_DIR.mkdir(parents=True, exist_ok=True)
        item_path = (ITEMS_DIR / f"{item_id}.json").resolve()
        if item_path.parent != ITEMS_DIR.resolve():
            return
        tmp_item = item_path.with_suffix(".tmp")
        tmp_item.write_text(json.dumps(lottie_obj, separators=(",", ":")), "utf-8")
        os.replace(tmp_item, item_path)

        items = [x for x in read_index() if x.get("id") != item_id]
        items.insert(0, {
            "id": item_id,
            "name": name[:80],
            "w": lottie_obj.get("w", 512),
            "h": lottie_obj.get("h", 512),
            "updatedAt": int(time.time()),
        })
        items.sort(key=item_sort_key, reverse=True)
        write_index_atomic(items)


async def remove_template_from_cache(item_id: str) -> bool:
    if not ITEM_ID_RE.match(item_id):
        return False
    async with catalog_lock:
        items = read_index()
        new_items = [x for x in items if x.get("id") != item_id]
        if len(new_items) == len(items):
            return False
        write_index_atomic(new_items)
        p = (ITEMS_DIR / f"{item_id}.json").resolve()
        if p.parent == ITEMS_DIR.resolve() and p.exists():
            p.unlink()
        return True


def seed_initial_cache() -> None:
    if read_index() or not SEED_DIR.is_dir():
        return
    ITEMS_DIR.mkdir(parents=True, exist_ok=True)
    items = []
    for p in sorted(SEED_DIR.iterdir()):
        if p.suffix.lower() not in {".json", ".tgs", ".lottie"} or not p.is_file():
            continue
        try:
            lottie_obj = unpack_to_lottie_json(p.read_bytes(), p.name)
            item_id = "seed_" + re.sub(r"[^a-zA-Z0-9_-]", "_", p.stem)[:48]
            (ITEMS_DIR / f"{item_id}.json").write_text(json.dumps(lottie_obj, separators=(",", ":")), "utf-8")
            items.append({"id": item_id, "name": p.name, "w": lottie_obj.get("w", 512), "h": lottie_obj.get("h", 512), "updatedAt": int(time.time())})
        except Exception as e:
            print(f"Seed skip {p.name}: {e}")
    if items:
        write_index_atomic(items)


async def ingest_message(msg: dict, item_id: str) -> str | None:
    caption = (msg.get("caption") or "").strip()
    if caption.lower() == "#delete":
        return None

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
        file_info = await tg_retry("getFile", json={"file_id": doc["file_id"]})
        raw = await download_tg_file(file_info["file_path"])
        lottie_obj = unpack_to_lottie_json(raw, fname or f"{item_id}.tgs")
        title = caption or fname or f"Стикер {item_id}"
        await save_template_to_cache(item_id, title, lottie_obj)
        return item_id

    sticker = msg.get("sticker")
    if sticker and sticker.get("is_animated"):
        if (sticker.get("file_size") or 0) > MAX_CHANNEL_FILE_BYTES:
            return None
        file_info = await tg_retry("getFile", json={"file_id": sticker["file_id"]})
        raw = await download_tg_file(file_info["file_path"])
        fname = f"{sticker.get('set_name') or 'sticker'}_{item_id}.tgs"
        lottie_obj = unpack_to_lottie_json(raw, fname)
        title = caption or (sticker.get("emoji") or "") or fname
        await save_template_to_cache(item_id, title, lottie_obj)
        return item_id

    return None


async def probe_max_channel_message_id(channel_ref: str) -> tuple[int, bool]:
    try:
        probe = await tg_retry(
            "sendMessage",
            json={"chat_id": channel_ref, "text": ".", "disable_notification": True},
        )
        mid = int(probe["message_id"])
        ignored_channel_msg_ids.add(mid)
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

        chat = await resolve_channel()
        channel_ref = resolved_channel_id or CHANNEL_ID
        existing_ids = {x.get("id") for x in read_index()}
        added = 0

        if chat and chat.get("pinned_message"):
            pm = chat["pinned_message"]
            pid = f"msg_{pm['message_id']}"
            if pid not in existing_ids:
                try:
                    if await ingest_message(pm, pid):
                        existing_ids.add(pid)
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
        if exact:
            id_iter = range(max_id, max(0, max_id - MAX_SYNC_MESSAGES), -1)
        else:
            id_iter = range(1, max_id + 1)

        misses_after_hit = 0
        for mid in id_iter:
            item_id = f"msg_{mid}"
            if item_id in existing_ids:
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
                        ignored_channel_msg_ids.add(int(fwd["message_id"]))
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
                    if await ingest_message(fwd, item_id):
                        existing_ids.add(item_id)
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


async def handle_update(upd: dict) -> None:
    post = upd.get("channel_post") or upd.get("edited_channel_post")
    if post and matches_channel(post.get("chat")):
        mid = int(post["message_id"])
        if mid in ignored_channel_msg_ids:
            ignored_channel_msg_ids.discard(mid)
            return
        fwd_chat = post.get("forward_from_chat") or {}
        if str(fwd_chat.get("id", "")) == str(post.get("chat", {}).get("id", "")):
            return

        item_id = f"msg_{mid}"
        caption = (post.get("caption") or "").strip().lower()
        if caption == "#delete":
            await remove_template_from_cache(item_id)
            return
        try:
            await ingest_message(post, item_id)
        except Exception as e:
            print("Channel ingest error:", scrub(str(e)))
        return

    msg = upd.get("message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    user_id = msg.get("from", {}).get("id")
    text = (msg.get("text") or "").strip()

    if user_id in ADMIN_IDS and (msg.get("document") or msg.get("sticker")):
        try:
            saved_id = await ingest_message(msg, f"adm_{msg['message_id']}")
            if saved_id:
                await tg("sendMessage", json={"chat_id": chat_id, "text": f"Добавлено в каталог (id: {saved_id})"})
        except Exception as e:
            await tg("sendMessage", json={"chat_id": chat_id, "text": f"Не удалось импортировать: {e}"})
        return

    if user_id in ADMIN_IDS and text == "/sync":
        await tg("sendMessage", json={"chat_id": chat_id, "text": "Синхронизация каталога с каналом…"})
        added = await sync_channel_history(force=True)
        await tg("sendMessage", json={"chat_id": chat_id, "text": f"Готово. Новых: {added}, всего: {len(read_index())}"})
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
                    "text": "Выберите шаблон из каталога, настройте текст или цвета и отправьте готовый .tgs обратно.",
                    "reply_markup": {
                        "inline_keyboard": [[{
                            "text": "Открыть каталог стикеров",
                            "web_app": {"url": WEBAPP_URL},
                        }]]
                    },
                },
            )
        else:
            await tg("sendMessage", json={"chat_id": chat_id, "text": "Укажите WEBAPP_URL в настройках сервера."})


async def polling_loop() -> None:
    offset = 0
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
        if CHANNEL_ID and not read_index():
            start_background_sync(force=False)
    except Exception as e:
        print("Bot init warning:", scrub(str(e)))

    while True:
        try:
            updates = await tg(
                "getUpdates",
                json={
                    "offset": offset,
                    "timeout": 25,
                    "allowed_updates": ["message", "channel_post", "edited_channel_post"],
                },
                timeout=35.0,
            )
            for upd in updates:
                offset = upd["update_id"] + 1
                await handle_update(upd)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print("Polling error:", scrub(str(e)))
            await asyncio.sleep(3)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global http_client
    seed_initial_cache()
    http_client = httpx.AsyncClient(timeout=30.0)
    task = asyncio.create_task(polling_loop())
    try:
        yield
    finally:
        if sync_task and not sync_task.done():
            sync_task.cancel()
            await asyncio.gather(sync_task, return_exceptions=True)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await http_client.aclose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = (
        "default-src 'self'; "
        "script-src 'self' https://telegram.org https://cdnjs.cloudflare.com; "
        "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
        "font-src 'self' https://fonts.gstatic.com https://cdn.jsdelivr.net; "
        "connect-src 'self' https://cdn.jsdelivr.net; "
        "img-src 'self' data: blob:; "
        "frame-ancestors 'self' https://web.telegram.org https://*.telegram.org;"
    )
    return response


def find_logo_file() -> Path | None:
    search_roots = [BASE_DIR, Path.cwd(), BASE_DIR / "assets", BASE_DIR / "static", BASE_DIR / "img"]
    for root in search_roots:
        if not root.is_dir():
            continue
        for p in root.iterdir():
            if p.is_file() and p.name.lower() == "logo.svg":
                return p
    return None


@app.get("/logo.svg")
async def get_logo():
    logo_path = find_logo_file()
    if logo_path:
        return FileResponse(logo_path, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=3600"})
    return Response(content=FALLBACK_LOGO_SVG, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=300"})


@app.get("/favicon.ico")
async def get_favicon():
    return Response(status_code=204)


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/catalog")
async def get_catalog(x_telegram_init_data: str | None = Header(default=None)):
    user = verify_init_data(x_telegram_init_data)
    check_rate_limit(f"cat:{user['id']}", limit=40, window_sec=60)

    items = read_index()
    cache_missing = not INDEX_FILE.exists() or not items
    if cache_missing and CHANNEL_ID:
        already_running = bool(sync_task and not sync_task.done())
        if not INDEX_FILE.exists() or not already_running and (time.monotonic() - last_sync_ts) > 15.0:
            task = start_background_sync(force=not INDEX_FILE.exists())
        else:
            task = sync_task
        if task and not task.done():
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=6.0)
            except asyncio.TimeoutError:
                pass
        items = read_index()

    syncing = bool(sync_task and not sync_task.done())
    return {"ok": True, "items": items, "syncing": syncing}


@app.get("/api/catalog/{item_id}")
async def get_catalog_item(item_id: str, x_telegram_init_data: str | None = Header(default=None)):
    user = verify_init_data(x_telegram_init_data)
    check_rate_limit(f"item:{user['id']}", limit=120, window_sec=60)
    if not ITEM_ID_RE.match(item_id):
        raise HTTPException(400, "Некорректный идентификатор шаблона")
    item_path = (ITEMS_DIR / f"{item_id}.json").resolve()
    if item_path.parent != ITEMS_DIR.resolve() or not item_path.is_file():
        raise HTTPException(404, "Шаблон не найден в кэше")
    return FileResponse(
        item_path,
        media_type="application/json",
        headers={"Cache-Control": "private, max-age=300"},
    )


@app.post("/api/send-tgs")
async def send_tgs(
    file: UploadFile = File(...),
    mode: str = Form("sticker"),
    emoji: str = Form("✨"),
    x_telegram_init_data: str | None = Header(default=None),
):
    user = verify_init_data(x_telegram_init_data)
    check_rate_limit(f"send:{user['id']}", limit=10, window_sec=60)
    raw = await read_limited_tgs(file)
    clean_emoji = (emoji.strip() or "✨")[:8]

    try:
        if mode == "document":
            await tg(
                "sendDocument",
                data={"chat_id": str(user["id"])},
                files={"document": ("sticker.tgs", raw, "application/x-tgsticker")},
            )
        else:
            await tg(
                "sendSticker",
                data={"chat_id": str(user["id"]), "emoji": clean_emoji},
                files={"sticker": ("sticker.tgs", raw, "application/x-tgsticker")},
            )
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/sticker-set")
async def sticker_set(
    file: UploadFile = File(...),
    name: str = Form(...),
    title: str = Form("Мои стикеры"),
    packType: str = Form("emoji"),
    emoji: str = Form("✨"),
    x_telegram_init_data: str | None = Header(default=None),
):
    user = verify_init_data(x_telegram_init_data)
    check_rate_limit(f"pack:{user['id']}", limit=8, window_sec=60)
    raw = await read_limited_tgs(file)

    bot_name = await get_bot_username()
    short_name = "".join(c for c in name.strip() if c.isalnum() or c == "_")[:40]
    if len(short_name) < 3:
        return {"ok": False, "error": "Слишком короткое имя набора"}
    suffix = f"_by_{bot_name}"
    if not short_name.lower().endswith(suffix.lower()):
        short_name += suffix

    sticker_meta = {
        "sticker": "attach://sticker_file",
        "format": "animated",
        "emoji_list": [(emoji.strip() or "✨")[:8]],
    }

    try:
        await tg(
            "addStickerToSet",
            data={"user_id": str(user["id"]), "name": short_name, "sticker": json.dumps(sticker_meta)},
            files={"sticker_file": ("sticker.tgs", raw, "application/x-tgsticker")},
        )
        return {"ok": True, "created": False, "url": f"https://t.me/addstickers/{short_name}"}
    except Exception as e:
        if "STICKERSET_INVALID" not in str(e):
            return {"ok": False, "error": str(e)}

    try:
        data = {
            "user_id": str(user["id"]),
            "name": short_name,
            "title": title.strip()[:64] or "Мои стикеры",
            "stickers": json.dumps([sticker_meta]),
        }
        if packType == "emoji":
            data["sticker_type"] = "custom_emoji"
        await tg(
            "createNewStickerSet",
            data=data,
            files={"sticker_file": ("sticker.tgs", raw, "application/x-tgsticker")},
        )
        return {"ok": True, "created": True, "url": f"https://t.me/addstickers/{short_name}"}
    except Exception as e:
        return {"ok": False, "error": str(e)}


app.mount("/", StaticFiles(directory=str(BASE_DIR), html=True), name="static")