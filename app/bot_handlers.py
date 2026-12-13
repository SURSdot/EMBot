import asyncio
import io
import json
import uuid
import zipfile

from app import billing, catalog_sync, telegram_client
from app.config import (
    CATEGORIES,
    MAX_ADMIN_ZIP_BYTES,
    MAX_CHANNEL_FILE_BYTES,
    logger,
    scrub,
    settings,
)
from app.lottie_engine import extract_admin_zip_sync, unpack_to_lottie_json
from app.models import STICKERSET_LINK_RE, TelegramAPIError
from app.repositories.supabase import sb_list_templates

admin_add_sessions: dict[int, dict] = {}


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
                await telegram_client.tg(
                    "editMessageText",
                    json={"chat_id": chat_id, "message_id": prompt_id, "text": text, "reply_markup": markup},
                )
                return
            except Exception:
                pass
        sent = await telegram_client.tg("sendMessage", json={"chat_id": chat_id, "text": text, "reply_markup": markup})
        sess["prompt_msg_id"] = sent["message_id"]
    except asyncio.CancelledError:
        pass
    except Exception as e:
        logger.warning("Category prompt error: %s", scrub(str(e)))


def _schedule_category_prompt(user_id: int, chat_id: int, sess: dict, delay: float = 0.85) -> None:
    old_task = sess.get("timer_task")
    if old_task and not old_task.done():
        old_task.cancel()
    sess["timer_task"] = asyncio.create_task(_send_category_prompt_delayed(user_id, chat_id, sess["id"], delay))


async def _collect_admin_message_into_session(msg: dict, sess: dict) -> int:
    added = 0
    doc = msg.get("document")
    if doc:
        fname = (doc.get("file_name") or "").strip()
        mime = (doc.get("mime_type") or "").lower()
        if fname.lower().endswith(".zip"):
            if (doc.get("file_size") or 0) > MAX_ADMIN_ZIP_BYTES:
                raise ValueError("ZIP-архив превышает 15 МБ")
            file_info = await telegram_client.tg_retry("getFile", json={"file_id": doc["file_id"]})
            raw_zip = await telegram_client.download_tg_file(file_info["file_path"], max_bytes=MAX_ADMIN_ZIP_BYTES)
            extracted = await asyncio.to_thread(extract_admin_zip_sync, raw_zip)
            sess["items"].extend(extracted)
            return len(extracted)

        is_supported = fname.lower().endswith((".json", ".tgs", ".lottie")) or mime in {"application/x-tgsticker", "application/gzip"}
        if is_supported:
            file_info = await telegram_client.tg_retry("getFile", json={"file_id": doc["file_id"]})
            raw = await telegram_client.download_tg_file(file_info["file_path"])
            lottie_obj = await asyncio.to_thread(unpack_to_lottie_json, raw, fname or "sticker.tgs")
            sess["items"].append({"lottie": lottie_obj, "name": fname or "sticker.tgs"})
            return 1

    sticker = msg.get("sticker")
    if sticker:
        if not sticker.get("is_animated"):
            raise ValueError("Поддерживаются только анимированные стикеры (.tgs / Lottie)")
        file_info = await telegram_client.tg_retry("getFile", json={"file_id": sticker["file_id"]})
        raw = await telegram_client.download_tg_file(file_info["file_path"])
        lottie_obj = await asyncio.to_thread(unpack_to_lottie_json, raw, "sticker.tgs")
        sess["items"].append({"lottie": lottie_obj, "name": sticker.get("emoji") or "sticker.tgs"})
        return 1

    text = (msg.get("text") or "").strip()
    m = STICKERSET_LINK_RE.search(text)
    if m:
        pack_name = m.group(1)
        sset = await telegram_client.tg("getStickerSet", json={"name": pack_name})
        for st in sset.get("stickers") or []:
            if not st.get("is_animated"):
                continue
            file_info = await telegram_client.tg_retry("getFile", json={"file_id": st["file_id"]})
            raw = await telegram_client.download_tg_file(file_info["file_path"])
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
    if not settings.channel_id:
        await telegram_client.tg(
            "editMessageText",
            json={"chat_id": chat_id, "message_id": message_id, "text": "CHANNEL_ID не задан в настройках сервера."},
        )
        return

    await catalog_sync.resolve_channel()
    channel_ref = catalog_sync.resolved_channel_id or settings.channel_id
    cat_label = CATEGORIES[category]
    items = sess["items"]

    try:
        await telegram_client.tg(
            "editMessageText",
            json={"chat_id": chat_id, "message_id": message_id, "text": f"Отправка в канал: 0 / {len(items)} ({cat_label})…"},
        )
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
            sent_msg = await telegram_client.tg_retry(
                "sendDocument",
                data={
                    "chat_id": channel_ref,
                    "caption": caption,
                    "disable_content_type_detection": "true",
                },
                files={"document": (fname, payload_bytes, mime)},
            )
            mid = int(sent_msg["message_id"])
            catalog_sync.mark_ignored_channel_msg(mid)
            sent_count += 1

            media = sent_msg.get("document") or sent_msg.get("sticker") or {}
            file_id = media.get("file_id")
            if not file_id:
                raise RuntimeError("Telegram не вернул file_id после отправки файла")
            kind = "document" if sent_msg.get("document") else "sticker"

            await catalog_sync.save_template_to_cache(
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
                await catalog_sync.remove_template_from_cache(entry["replace_id"])
            saved_count += 1
        except Exception as e:
            last_error = scrub(str(e))
            logger.warning("Publish item %s error: %s", idx, last_error)
        await asyncio.sleep(0.35)

    summary = f"Готово. Отправлено в канал: {sent_count} из {len(items)} ({cat_label})."
    if settings.supabase_enabled:
        summary += f"\nСохранено в Supabase: {saved_count}."
    else:
        summary += f"\nSupabase отключён (URL={bool(settings.supabase_url)}, KEY={bool(settings.supabase_key)})."
    if last_error:
        summary += f"\nОшибка: {last_error[:300]}"

    try:
        await telegram_client.tg(
            "editMessageText",
            json={"chat_id": chat_id, "message_id": message_id, "text": summary},
        )
    except Exception:
        pass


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
            ok = await billing.db_check_pre_checkout(payload, uid, currency, total)
        except Exception as e:
            logger.error("db_check_pre_checkout error: %s", scrub(str(e)))
            ok = False
            err_msg = "Временная ошибка проверки счёта, попробуйте ещё раз"
        try:
            if ok:
                await telegram_client.tg("answerPreCheckoutQuery", json={"pre_checkout_query_id": qid, "ok": True})
            else:
                await telegram_client.tg(
                    "answerPreCheckoutQuery",
                    json={"pre_checkout_query_id": qid, "ok": False, "error_message": err_msg},
                )
        except Exception as e:
            logger.warning("answerPreCheckoutQuery error: %s", scrub(str(e)))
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
            if len(parts) == 3 and uid in settings.admin_ids:
                _, session_id, action = parts
                sess = admin_add_sessions.get(uid)
                if not sess or sess.get("id") != session_id:
                    await telegram_client.tg("answerCallbackQuery", json={"callback_query_id": cq_id, "text": "Сессия уже завершена"})
                    return
                timer_task = sess.get("timer_task")
                if timer_task and not timer_task.done():
                    timer_task.cancel()

                if action == "cancel":
                    admin_add_sessions.pop(uid, None)
                    await telegram_client.tg("answerCallbackQuery", json={"callback_query_id": cq_id, "text": "Отменено"})
                    if cq_chat_id and cq_msg_id:
                        await telegram_client.tg(
                            "editMessageText", json={"chat_id": cq_chat_id, "message_id": cq_msg_id, "text": "Добавление отменено."}
                        )
                    return

                if action in CATEGORIES:
                    admin_add_sessions.pop(uid, None)
                    await telegram_client.tg(
                        "answerCallbackQuery", json={"callback_query_id": cq_id, "text": f"Категория: {CATEGORIES[action]}"}
                    )
                    if cq_chat_id and cq_msg_id:
                        asyncio.create_task(_publish_session_to_channel(uid, cq_chat_id, cq_msg_id, sess, action))
                    return

        try:
            await telegram_client.tg("answerCallbackQuery", json={"callback_query_id": cq_id})
        except Exception:
            pass
        return

    post = upd.get("channel_post") or upd.get("edited_channel_post")
    if post and catalog_sync.matches_channel(post.get("chat")):
        mid = int(post["message_id"])
        if mid in catalog_sync.ignored_channel_msg_ids:
            catalog_sync.ignored_channel_msg_ids.pop(mid, None)
            return
        fwd_chat = post.get("forward_from_chat") or {}
        if str(fwd_chat.get("id", "")) == str(post.get("chat", {}).get("id", "")):
            return

        fallback_id = f"msg_{mid}"
        caption = (post.get("caption") or "").strip()
        if caption.lower() == "#delete":
            await catalog_sync.remove_template_from_cache(fallback_id)
            return
        try:
            await catalog_sync.ingest_message(post, fallback_id)
        except Exception as e:
            logger.warning("Channel ingest error: %s", scrub(str(e)))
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
        credited = await billing.db_mark_invoice_paid(payload, user_id, currency, total, charge_id)
        if credited:
            try:
                await telegram_client.tg(
                    "sendMessage",
                    json={
                        "chat_id": chat_id,
                        "text": f"Оплата {total} ⭐ зачислена. Доступен 1 новый стикерпак любого размера.",
                    },
                )
            except Exception as e:
                logger.warning("Payment receipt send error: %s", scrub(str(e)))
        return

    if user_id in settings.admin_ids and text == "/dbtest":
        key = settings.supabase_key
        key_kind = (
            "sb_secret" if key.startswith("sb_secret_")
            else "sb_publishable" if key.startswith("sb_publishable_")
            else "jwt" if key.startswith("eyJ")
            else "none"
        )
        info = f"SUPABASE_ENABLED={settings.supabase_enabled}\nURL={settings.supabase_url or '—'}\nKEY={key_kind}"
        if settings.supabase_enabled:
            try:
                rows = await sb_list_templates()
                info += f"\nЗаписей в stixy_templates: {len(rows)}"
            except Exception as e:
                info += f"\nОшибка запроса: {scrub(str(e))[:250]}"
        await telegram_client.tg("sendMessage", json={"chat_id": chat_id, "text": info})
        return

    if user_id in settings.admin_ids and text == "/addstickers":
        old = admin_add_sessions.pop(user_id, None)
        if old and old.get("timer_task") and not old["timer_task"].done():
            old["timer_task"].cancel()
        admin_add_sessions[user_id] = {
            "id": uuid.uuid4().hex[:10],
            "items": [],
            "prompt_msg_id": None,
            "timer_task": None,
        }
        await telegram_client.tg(
            "sendMessage",
            json={
                "chat_id": chat_id,
                "text": "Отправьте 1 стикер или пачку стикеров (.tgs, .json, .lottie, .zip или ссылку t.me/addstickers/...).\nДля отмены — /cancel",
            },
        )
        return

    if user_id in settings.admin_ids and text == "/pushchannel":
        old = admin_add_sessions.pop(user_id, None)
        if old and old.get("timer_task") and not old["timer_task"].done():
            old["timer_task"].cancel()

        adm_ids: list[str] = []
        seen: set[str] = set()
        if settings.supabase_enabled:
            try:
                for r in await sb_list_templates():
                    rid = str(r.get("id") or "")
                    if rid.startswith("adm_") and rid not in seen:
                        seen.add(rid)
                        adm_ids.append(rid)
            except Exception:
                pass
        for x in catalog_sync.read_index():
            xid = str(x.get("id") or "")
            if xid.startswith("adm_") and xid not in seen:
                seen.add(xid)
                adm_ids.append(xid)

        if not adm_ids:
            await telegram_client.tg("sendMessage", json={"chat_id": chat_id, "text": "Нет стикеров (adm_*), ожидающих отправки в канал."})
            return

        sess = {
            "id": uuid.uuid4().hex[:10],
            "items": [],
            "prompt_msg_id": None,
            "timer_task": None,
        }
        for aid in adm_ids:
            try:
                p = await catalog_sync.ensure_template_cached(aid)
                if p and p.is_file():
                    lottie_obj = json.loads(p.read_text("utf-8"))
                    sess["items"].append({"lottie": lottie_obj, "name": aid, "replace_id": aid})
            except Exception as e:
                logger.warning("pushchannel load %s error: %s", aid, scrub(str(e)))

        if not sess["items"]:
            await telegram_client.tg("sendMessage", json={"chat_id": chat_id, "text": "Не удалось загрузить ни одного adm_* файла."})
            return

        admin_add_sessions[user_id] = sess
        sent = await telegram_client.tg(
            "sendMessage",
            json={
                "chat_id": chat_id,
                "text": f"Найдено неотправленных стикеров: {len(sess['items'])}. Выберите категорию для публикации в канал:",
                "reply_markup": _session_category_markup(sess["id"]),
            },
        )
        sess["prompt_msg_id"] = sent["message_id"]
        return

    if user_id in settings.admin_ids and text == "/cancel":
        old = admin_add_sessions.pop(user_id, None)
        if old and old.get("timer_task") and not old["timer_task"].done():
            old["timer_task"].cancel()
        await telegram_client.tg("sendMessage", json={"chat_id": chat_id, "text": "Отменено." if old else "Нет активной загрузки."})
        return

    if user_id in settings.admin_ids and (user_id in admin_add_sessions or msg.get("document") or msg.get("sticker")):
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
                await telegram_client.tg(
                    "sendMessage",
                    json={"chat_id": chat_id, "text": "Формат не поддерживается. Отправьте .tgs, .json, .lottie или .zip."},
                )
                return
        except Exception as e:
            if created_implicitly and not sess["items"]:
                admin_add_sessions.pop(user_id, None)
            await telegram_client.tg("sendMessage", json={"chat_id": chat_id, "text": f"Ошибка чтения: {scrub(str(e))[:200]}"})
            return

    if user_id in settings.admin_ids and text == "/sync":
        await telegram_client.tg("sendMessage", json={"chat_id": chat_id, "text": "Синхронизация каталога с каналом запущена в фоне…"})

        async def _run_sync_notify() -> None:
            try:
                added = await catalog_sync.sync_channel_history(force=True)
                await telegram_client.tg(
                    "sendMessage",
                    json={"chat_id": chat_id, "text": f"Готово. Новых: {added}, всего: {len(catalog_sync.read_index())}"},
                )
            except Exception as e:
                await telegram_client.tg(
                    "sendMessage",
                    json={"chat_id": chat_id, "text": f"Ошибка синхронизации: {scrub(str(e))[:200]}"},
                )

        asyncio.create_task(_run_sync_notify())
        return

    if user_id in settings.admin_ids and text == "/reload":
        restored = await catalog_sync.restore_catalog_from_supabase()
        await telegram_client.tg("sendMessage", json={"chat_id": chat_id, "text": f"Обновлено из Supabase: {len(restored)} шаблонов"})
        return

    if user_id in settings.admin_ids and text.startswith("/grant"):
        parts = text.split()
        target_uid = int(parts[1]) if len(parts) > 1 and parts[1].lstrip("-").isdigit() else user_id
        amount = int(parts[2]) if len(parts) > 2 and parts[2].lstrip("-").isdigit() else 1
        new_bal = await billing.db_grant_credits(target_uid, amount)
        await telegram_client.tg(
            "sendMessage", json={"chat_id": chat_id, "text": f"Пользователю {target_uid} начислено: {amount}. Баланс паков: {new_bal}"}
        )
        return

    if user_id in settings.admin_ids and text.startswith("/del "):
        target_id = text.split(maxsplit=1)[1].strip()
        ok = await catalog_sync.remove_template_from_cache(target_id)
        await telegram_client.tg("sendMessage", json={"chat_id": chat_id, "text": "Удалено" if ok else "Не найдено"})
        return

    if text.startswith("/start"):
        if settings.webapp_url:
            await telegram_client.tg(
                "sendMessage",
                json={
                    "chat_id": chat_id,
                    "text": f"Создавайте анимированные стикеры и эмодзи в Stixy. Новый пак любого размера — {settings.pack_price_stars} ⭐, пополнение уже созданного пака бесплатно.",
                    "reply_markup": {
                        "inline_keyboard": [[{
                            "text": "Открыть Stixy",
                            "web_app": {"url": settings.webapp_url},
                        }]]
                    },
                },
            )
        else:
            await telegram_client.tg("sendMessage", json={"chat_id": chat_id, "text": "Укажите WEBAPP_URL в настройках сервера."})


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
            logger.warning("Update handler error: %s", scrub(str(e)))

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
        await telegram_client.tg("deleteWebhook", json={"drop_pending_updates": False})
        await catalog_sync.resolve_channel()
        if settings.webapp_url:
            await telegram_client.tg(
                "setChatMenuButton",
                json={
                    "menu_button": {
                        "type": "web_app",
                        "text": "Каталог",
                        "web_app": {"url": settings.webapp_url},
                    }
                },
            )
        restored = await catalog_sync.restore_catalog_from_supabase()
        if not restored and settings.channel_id and not catalog_sync.read_index():
            catalog_sync.start_background_sync(force=False)
    except Exception as e:
        logger.warning("Bot init warning: %s", scrub(str(e)))

    try:
        while True:
            try:
                updates = await telegram_client.tg(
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
                    logger.warning("Polling 409 conflict (streak=%s), backing off %ss", conflict_streak, delay)
                    await asyncio.sleep(delay)
                else:
                    logger.warning("Polling TG error: %s", scrub(str(e)))
                    await asyncio.sleep(3)
            except Exception as e:
                logger.warning("Polling error: %s", scrub(str(e)))
                await asyncio.sleep(3)
    finally:
        for t in list(active_tasks):
            if not t.done():
                t.cancel()
        if active_tasks:
            await asyncio.gather(*active_tasks, return_exceptions=True)
