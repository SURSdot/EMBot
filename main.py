import asyncio
import hashlib
import hmac
import json
import os
from contextlib import asynccontextmanager
from urllib.parse import parse_qsl

import httpx
from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.staticfiles import StaticFiles

BOT_TOKEN = os.environ["BOT_TOKEN"]
RENDER_PROXY_URL = os.getenv("RENDER_PROXY_URL", "https://api.telegram.org").rstrip("/")
SPACE_HOST = os.getenv("SPACE_HOST", "")
WEBAPP_URL = os.getenv("WEBAPP_URL") or (f"https://{SPACE_HOST}" if SPACE_HOST else "")

TG_API = f"{RENDER_PROXY_URL}/bot{BOT_TOKEN}"

http_client: httpx.AsyncClient | None = None
bot_username_cache: str | None = None


async def tg(method: str, **kwargs) -> dict:
    assert http_client is not None
    r = await http_client.post(f"{TG_API}/{method}", **kwargs)
    data = r.json()
    if not data.get("ok"):
        raise RuntimeError(data.get("description", f"Telegram error on {method}"))
    return data["result"]


async def get_bot_username() -> str:
    global bot_username_cache
    if not bot_username_cache:
        me = await tg("getMe")
        bot_username_cache = me["username"]
    return bot_username_cache


def verify_init_data(init_data: str | None) -> dict:
    if not init_data:
        raise HTTPException(401, "Отсутствует X-Telegram-Init-Data")
    data = dict(parse_qsl(init_data, keep_blank_values=True))
    received_hash = data.pop("hash", None)
    if not received_hash:
        raise HTTPException(401, "Нет подписи hash")

    check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret_key = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected_hash = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected_hash, received_hash):
        raise HTTPException(401, "Недействительная подпись Telegram")

    return json.loads(data["user"])


async def handle_update(upd: dict) -> None:
    msg = upd.get("message")
    if not msg:
        return
    chat_id = msg["chat"]["id"]
    text = (msg.get("text") or "").strip()

    if text.startswith("/start"):
        if WEBAPP_URL:
            await tg(
                "sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": "Нажмите кнопку ниже, чтобы открыть редактор .tgs и .lottie:",
                    "reply_markup": {
                        "inline_keyboard": [[{
                            "text": "Открыть мастерскую стикеров",
                            "web_app": {"url": WEBAPP_URL},
                        }]]
                    },
                },
            )
        else:
            await tg(
                "sendMessage",
                json={"chat_id": chat_id, "text": "Задайте переменную WEBAPP_URL (или запустите на HF Spaces)."},
            )
    elif text.startswith("/help"):
        await tg(
            "sendMessage",
            json={"chat_id": chat_id, "text": "Откройте мастерскую через /start, отредактируйте .tgs и отправьте его обратно сюда."},
        )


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
                        "text": "Редактор",
                        "web_app": {"url": WEBAPP_URL},
                    }
                },
            )
    except Exception as e:
        print("Init bot warning:", e)

    while True:
        try:
            updates = await tg("getUpdates", json={"offset": offset, "timeout": 25}, timeout=35.0)
            for upd in updates:
                offset = upd["update_id"] + 1
                await handle_update(upd)
        except asyncio.CancelledError:
            break
        except Exception as e:
            print("Polling error:", e)
            await asyncio.sleep(3)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global http_client
    http_client = httpx.AsyncClient(timeout=30.0)
    task = asyncio.create_task(polling_loop())
    try:
        yield
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        await http_client.aclose()


app = FastAPI(lifespan=lifespan)


@app.get("/health")
async def health():
    try:
        return {"ok": True, "botUsername": await get_bot_username()}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/send-tgs")
async def send_tgs(
    file: UploadFile = File(...),
    mode: str = Form("sticker"),
    emoji: str = Form("✨"),
    x_telegram_init_data: str | None = Header(default=None),
):
    user = verify_init_data(x_telegram_init_data)
    raw = await file.read()
    if len(raw) > 65536:
        return {"ok": False, "error": "Размер .tgs превышает лимит 64 КБ"}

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
                data={"chat_id": str(user["id"]), "emoji": emoji.strip() or "✨"},
                files={"sticker": ("sticker.tgs", raw, "application/x-tgsticker")},
            )
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "error": str(e)}


@app.post("/api/sticker-set")
async def sticker_set(
    file: UploadFile = File(...),
    name: str = Form(...),
    title: str = Form("Мои эмодзи"),
    packType: str = Form("emoji"),
    emoji: str = Form("✨"),
    x_telegram_init_data: str | None = Header(default=None),
):
    user = verify_init_data(x_telegram_init_data)
    raw = await file.read()
    if len(raw) > 65536:
        return {"ok": False, "error": "Размер .tgs превышает лимит 64 КБ"}

    bot_name = await get_bot_username()
    short_name = "".join(c for c in name.strip() if c.isalnum() or c == "_")
    suffix = f"_by_{bot_name}"
    if not short_name.lower().endswith(suffix.lower()):
        short_name += suffix

    sticker_meta = {
        "sticker": "attach://sticker_file",
        "format": "animated",
        "emoji_list": [emoji.strip() or "✨"],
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
            "title": title.strip()[:64] or "Мои эмодзи",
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


# Раздача фронтенда (должна быть последней, после всех API-роутов)
app.mount("/", StaticFiles(directory=".", html=True), name="static")