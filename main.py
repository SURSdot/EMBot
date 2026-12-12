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

BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = str(os.environ.get("CHANNEL_ID", "")).strip()
RENDER_PROXY_URL = os.getenv("RENDER_PROXY_URL", "https://api.telegram.org").rstrip("/")
PROXY_SECRET = os.getenv("PROXY_SECRET", "")
SPACE_HOST = os.getenv("SPACE_HOST", "")
WEBAPP_URL = os.getenv("WEBAPP_URL") or (f"https://{SPACE_HOST}" if SPACE_HOST else "")
INIT_DATA_TTL_SEC = int(os.getenv("INIT_DATA_TTL_SEC", "7200"))

ADMIN_IDS = {int(x) for x in os.getenv("ADMIN_IDS", "").split(",") if x.strip().isdigit()}
ALLOWED_USER_IDS = {int(x) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip().isdigit()}

DEFAULT_CACHE = "/data/tg_cache" if os.path.isdir("/data") and os.access("/data", os.W_OK) else "./cache"
CACHE_DIR = Path(os.getenv("CACHE_DIR", DEFAULT_CACHE)).resolve()
ITEMS_DIR = CACHE_DIR / "items"
INDEX_FILE = CACHE_DIR / "index.json"
SEED_DIR = Path("./seed")

MAX_TGS_BYTES = 65_536
MAX_UNPACKED_TGS_BYTES = 1_048_576
MAX_CHANNEL_FILE_BYTES = 2 * 1024 * 1024
MAX_CHANNEL_UNPACKED_BYTES = 4 * 1024 * 1024
ITEM_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")

TG_API = f"{RENDER_PROXY_URL}/bot{BOT_TOKEN}"
TG_FILE = f"{RENDER_PROXY_URL}/file/bot{BOT_TOKEN}"

http_client: httpx.AsyncClient | None = None
bot_username_cache: str | None = None
catalog_lock = asyncio.Lock()
rate_buckets: dict[str, deque[float]] = defaultdict(deque)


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
        raise RuntimeError("Ошибка связи с Telegram API")
    if not data.get("ok"):
        raise RuntimeError(scrub(str(data.get("description", f"Telegram error ({method})"))))
    return data["result"]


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
    # GZIP (.tgs)
    if raw[:2] == b"\x1f\x8b":
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            unpacked = gz.read(MAX_CHANNEL_UNPACKED_BYTES + 1)
        if len(unpacked) > MAX_CHANNEL_UNPACKED_BYTES:
            raise ValueError("Распакованный .tgs слишком велик")
        return validate_lottie_dict(json.loads(unpacked.decode("utf-8")))

    # ZIP (.lottie)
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

    # Обычный JSON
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


async def ingest_document_message(msg: dict, item_id: str) -> str | None:
    doc = msg.get("document")
    if not doc:
        return None
    fname = (doc.get("file_name") or "").strip()
    if not fname.lower().endswith((".json", ".tgs", ".lottie")):
        return None
    if (doc.get("file_size") or 0) > MAX_CHANNEL_FILE_BYTES:
        return None

    file_info = await tg("getFile", json={"file_id": doc["file_id"]})
    raw = await download_tg_file(file_info["file_path"])
    lottie_obj = unpack_to_lottie_json(raw, fname)
    title = (msg.get("caption") or "").strip() or fname
    await save_template_to_cache(item_id, title, lottie_obj)
    return item_id


async def handle_update(upd: dict) -> None:
    # Посты и правки из привязанного приватного канала
    post = upd.get("channel_post") or upd.get("edited_channel_post")
    if post and CHANNEL_ID and str(post.get("chat", {}).get("id")) == CHANNEL_ID:
        item_id = f"msg_{post['message_id']}"
        caption = (post.get("caption") or "").strip().lower()
        if caption == "#delete":
            await remove_template_from_cache(item_id)
            return
        try:
            await ingest_document_message(post, item_id)
        except Exception as e:
            print("Channel ingest error:", scrub(str(e)))
        return

    msg = upd.get("message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    user_id = msg.get("from", {}).get("id")
    text = (msg.get("text") or "").strip()

    # Админ может переслать файлы боту в личку, чтобы пополнить кэш
    if user_id in ADMIN_IDS and msg.get("document"):
        try:
            saved_id = await ingest_document_message(msg, f"adm_{msg['message_id']}")
            if saved_id:
                await tg("sendMessage", json={"chat_id": chat_id, "text": f"Добавлено в каталог (id: {saved_id})"})
        except Exception as e:
            await tg("sendMessage", json={"chat_id": chat_id, "text": f"Не удалось импортировать: {e}"})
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


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/api/catalog")
async def get_catalog(x_telegram_init_data: str | None = Header(default=None)):
    user = verify_init_data(x_telegram_init_data)
    check_rate_limit(f"cat:{user['id']}", limit=40, window_sec=60)
    return {"ok": True, "items": read_index()}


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


app.mount("/", StaticFiles(directory=".", html=True), name="static")