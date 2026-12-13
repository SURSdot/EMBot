import asyncio
import json
import re
import time
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, Header, HTTPException, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app import billing, bot_handlers, catalog_sync, telegram_client
from app.config import BASE_DIR, FALLBACK_SVGS, STYLES_DIR, logger, scrub, settings
from app.lottie_engine import build_tgs_bytes_sync
from app.models import ITEM_ID_RE, StickerSetRequest, TelegramAPIError
from app.repositories.sqlite import init_db
from app.security import check_rate_limit, verify_init_data

STYLE_MEDIA_TYPES = {
    ".css": "text/css",
    ".svg": "image/svg+xml",
    ".woff": "font/woff",
    ".woff2": "font/woff2",
    ".ttf": "font/ttf",
}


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


def _safe_tg_pack_error(err: Exception) -> str:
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


@asynccontextmanager
async def lifespan(_app: FastAPI):
    billing.validate_storage_config()
    logger.info(
        "Stixy startup: supabase=%s, channel=%s, cache=%s",
        settings.supabase_enabled,
        bool(settings.channel_id),
        settings.cache_dir,
    )
    if not settings.supabase_enabled:
        init_db()
    catalog_sync.seed_initial_cache()
    telegram_client.http_client = httpx.AsyncClient(timeout=30.0)
    poll_task = asyncio.create_task(bot_handlers.polling_loop())
    reconcile_task = asyncio.create_task(billing.reconciliation_loop())
    try:
        yield
    finally:
        for bg in (catalog_sync.sync_task, catalog_sync.hydrate_task, reconcile_task):
            if bg and not bg.done():
                bg.cancel()
                await asyncio.gather(bg, return_exceptions=True)
        poll_task.cancel()
        await asyncio.gather(poll_task, return_exceptions=True)
        await telegram_client.http_client.aclose()


def create_app() -> FastAPI:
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
        credits, packs = await billing.db_get_user_state(uid)
        return {"ok": True, "price": settings.pack_price_stars, "credits": credits, "packs": packs}

    @app.get("/api/catalog")
    async def get_catalog(x_telegram_init_data: str | None = Header(default=None)):
        user = verify_init_data(x_telegram_init_data)
        check_rate_limit(f"cat:{user['id']}", limit=40, window_sec=60)

        items = catalog_sync.read_index()
        if not items and settings.supabase_enabled:
            items = await catalog_sync.restore_catalog_from_supabase()

        cache_missing = not settings.index_file.exists() or not items
        if cache_missing and settings.channel_id:
            already_running = bool(catalog_sync.sync_task and not catalog_sync.sync_task.done())
            if not settings.index_file.exists() or (not already_running and (time.monotonic() - catalog_sync.last_sync_ts) > 15.0):
                catalog_sync.start_background_sync(force=not settings.index_file.exists())

        syncing = bool(catalog_sync.sync_task and not catalog_sync.sync_task.done())
        return {"ok": True, "items": items, "syncing": syncing}

    @app.get("/api/catalog/{item_id}")
    async def get_catalog_item_preview(item_id: str, x_telegram_init_data: str | None = Header(default=None)):
        user = verify_init_data(x_telegram_init_data)
        check_rate_limit(f"item:{user['id']}", limit=120, window_sec=60)
        if not ITEM_ID_RE.match(item_id):
            raise HTTPException(400, "Некорректный идентификатор шаблона")

        prev_path = (settings.previews_dir / f"{item_id}.json").resolve()
        if prev_path.parent != settings.previews_dir.resolve():
            raise HTTPException(400, "Некорректный путь")

        if not prev_path.is_file():
            await catalog_sync.ensure_template_cached(item_id)

        if not prev_path.is_file():
            raise HTTPException(404, "Шаблон не найден")

        return FileResponse(
            prev_path,
            media_type="application/json",
            headers={"Cache-Control": "private, max-age=3600"},
        )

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
        orig_path = await catalog_sync.ensure_template_cached(req.itemId)
        if not orig_path or not orig_path.is_file():
            return {"ok": False, "error": "Шаблон не найден на сервере"}

        raw_name = "".join(c for c in req.packName.strip() if c.isalnum() or c == "_")
        if not re.match(r"^[a-zA-Z][a-zA-Z0-9_]{2,63}$", raw_name):
            return {"ok": False, "error": "Имя набора: от 3 символов латиницы, цифр или _"}

        bot_name = await telegram_client.get_bot_username()
        suffix = f"_by_{bot_name}"
        short_name = raw_name if raw_name.lower().endswith(suffix.lower()) else f"{raw_name}{suffix}"
        if len(short_name) > 64:
            max_len = max(3, 64 - len(suffix))
            return {"ok": False, "error": f"Имя набора слишком длинное (макс. {max_len} символов)"}
        clean_title = req.packTitle.strip()[:64] or "Мои стикеры"
        clean_emoji = (req.emoji.strip() or "✨")[:8]
        pack_type = "emoji" if req.packType == "emoji" else "sticker"

        try:
            async with catalog_sync.lottie_cpu_sem:
                tgs_bytes = await asyncio.to_thread(build_tgs_bytes_sync, orig_path, req)
        except Exception as e:
            logger.warning("Server Lottie build error: %s", scrub(str(e)))
            return {"ok": False, "error": "Не удалось собрать стикер"}

        if len(tgs_bytes) > 65_536:
            return {"ok": False, "error": f"Размер .tgs {(len(tgs_bytes) / 1024):.1f} КБ превышает лимит 64 КБ — сократите текст или цвета"}

        repo = billing.get_billing_repo()
        try:
            res = await repo.reserve_pack_credit(uid, short_name, clean_title, pack_type)
        except Exception as e:
            logger.warning("reserve_pack_credit error: %s", scrub(str(e)))
            return {"ok": False, "error": "Временная ошибка базы данных, попробуйте позже"}
        if res.get("conflict"):
            return {"ok": False, "error": "Создание этого пака уже выполняется, подождите"}

        if not res.get("ok"):
            _, packs = await repo.get_user_state(uid)
            try:
                invoice_url = await billing.create_stars_invoice_link(uid, clean_title)
                return {
                    "ok": False,
                    "payment_required": True,
                    "price": settings.pack_price_stars,
                    "invoice_url": invoice_url,
                    "credits": int(res.get("credits") or 0),
                    "packs": packs,
                }
            except Exception as e:
                logger.warning("create_stars_invoice_link error: %s", scrub(str(e)))
                return {"ok": False, "error": "Не удалось выставить счёт. Попробуйте позже"}

        sticker_meta = {
            "sticker": "attach://sticker_file",
            "format": "animated",
            "emoji_list": [clean_emoji],
        }

        if res.get("is_paid"):
            try:
                await telegram_client.tg(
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
                    logger.warning("addStickerToSet error: %s", scrub(str(e)))
                    return {"ok": False, "error": _safe_tg_pack_error(e)}
                try:
                    data = {
                        "user_id": str(uid),
                        "name": short_name,
                        "title": clean_title,
                        "stickers": json.dumps([sticker_meta]),
                    }
                    if pack_type == "emoji":
                        data["sticker_type"] = "custom_emoji"
                    await telegram_client.tg(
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
                    logger.warning("createNewStickerSet recreate error: %s", scrub(str(e2)))
                    return {"ok": False, "error": _safe_tg_pack_error(e2)}

        reservation_id = str(res["reservation_id"])
        pack_exists = False
        prev_count = 0
        try:
            sset = await telegram_client.tg("getStickerSet", json={"name": short_name})
            pack_exists = True
            prev_count = len((sset or {}).get("stickers") or []) if isinstance(sset, dict) else 0
        except TelegramAPIError as e:
            if "STICKERSET_INVALID" not in str(e):
                logger.warning("getStickerSet error: %s", scrub(str(e)))
                await repo.refund_pack_reservation(reservation_id, uid)
                return {"ok": False, "error": _safe_tg_pack_error(e)}
        except Exception as e:
            logger.warning("getStickerSet unexpected error: %s", scrub(str(e)))
            await repo.refund_pack_reservation(reservation_id, uid)
            return {"ok": False, "error": _safe_tg_pack_error(e)}

        created = False
        try:
            if pack_exists:
                await telegram_client.tg(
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
                await telegram_client.tg(
                    "createNewStickerSet",
                    data=data,
                    files={"sticker_file": ("sticker.tgs", tgs_bytes, "application/x-tgsticker")},
                )
                created = True
        except Exception as e:
            logger.warning("StickerSet TG mutation error: %s", scrub(str(e)))
            err_upper = str(e).upper()
            if pack_exists and ("STICKERSET_INVALID" in err_upper or "PEER_ID_INVALID" in err_upper):
                await repo.refund_pack_reservation(reservation_id, uid)
                return {"ok": False, "error": "Это короткое имя уже занято — выберите другое"}
            try:
                sset_after = await telegram_client.tg("getStickerSet", json={"name": short_name})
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

    return app
