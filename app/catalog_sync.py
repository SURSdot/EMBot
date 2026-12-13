import asyncio
import json
import os
import re
import time
from pathlib import Path

from app import telegram_client
from app.config import MAX_CHANNEL_FILE_BYTES, logger, scrub, settings
from app.lottie_engine import make_preview_lottie, unpack_to_lottie_json
from app.models import ITEM_ID_RE, UUID_RE, TelegramAPIError
from app.repositories.supabase import (
    sb_delete_template,
    sb_get_template,
    sb_list_templates,
    sb_upsert_template,
)

catalog_lock = asyncio.Lock()
sync_lock = asyncio.Lock()
lottie_cpu_sem = asyncio.Semaphore(4)
hydrate_locks: dict[str, asyncio.Lock] = {}
sync_task: asyncio.Task | None = None
hydrate_task: asyncio.Task | None = None
last_sync_ts: float = 0.0
resolved_channel_id: str | None = None
resolved_channel_username: str | None = None
ignored_channel_msg_ids: dict[int, float] = {}


def mark_ignored_channel_msg(mid: int) -> None:
    ignored_channel_msg_ids[mid] = time.monotonic()
    while len(ignored_channel_msg_ids) > 1000:
        oldest = next(iter(ignored_channel_msg_ids))
        ignored_channel_msg_ids.pop(oldest, None)


def _get_hydrate_lock(item_id: str) -> asyncio.Lock:
    lock = hydrate_locks.get(item_id)
    if lock is None:
        lock = asyncio.Lock()
        hydrate_locks[item_id] = lock
    return lock


async def resolve_channel() -> dict | None:
    global resolved_channel_id, resolved_channel_username
    if not settings.channel_id:
        return None
    try:
        chat = await telegram_client.tg("getChat", json={"chat_id": settings.channel_id})
        resolved_channel_id = str(chat["id"])
        uname = chat.get("username")
        resolved_channel_username = uname.lower() if uname else None
        return chat
    except Exception as e:
        logger.warning("resolve_channel warning: %s", scrub(str(e)))
        if settings.channel_id.lstrip("-").isdigit():
            resolved_channel_id = settings.channel_id
        return None


def matches_channel(chat: dict | None) -> bool:
    if not settings.channel_id or not chat:
        return False
    cid = str(chat.get("id", ""))
    if resolved_channel_id and cid == resolved_channel_id:
        return True
    if cid == settings.channel_id:
        return True
    uname = (chat.get("username") or "").lower()
    if resolved_channel_username and uname == resolved_channel_username:
        return True
    if settings.channel_id.startswith("@") and uname == settings.channel_id[1:].lower():
        return True
    return False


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
    if not settings.index_file.exists():
        return []
    try:
        data = json.loads(settings.index_file.read_text("utf-8"))
        return data if isinstance(data, list) else []
    except Exception:
        return []


def write_index_atomic(items: list[dict]) -> None:
    settings.cache_dir.mkdir(parents=True, exist_ok=True)
    tmp = settings.index_file.with_suffix(".tmp")
    tmp.write_text(json.dumps(items, ensure_ascii=False), "utf-8")
    os.replace(tmp, settings.index_file)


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


def prune_disk_cache(max_bytes: int | None = None) -> None:
    limit = settings.max_disk_cache_bytes if max_bytes is None else max_bytes
    items_dir = settings.items_dir
    previews_dir = settings.previews_dir
    if limit <= 0 or not items_dir.is_dir():
        return
    entries: list[tuple[float, str, int]] = []
    total = 0
    for item_path in items_dir.glob("*.json"):
        if not item_path.is_file():
            continue
        prev_path = previews_dir / item_path.name
        size = item_path.stat().st_size + (prev_path.stat().st_size if prev_path.is_file() else 0)
        mtime = item_path.stat().st_mtime
        entries.append((mtime, item_path.name, size))
        total += size
    if total <= limit:
        return
    entries.sort(key=lambda x: x[0])
    for _mtime, fname, size in entries:
        if total <= limit:
            break
        for folder in (items_dir, previews_dir):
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
        preview_obj = await asyncio.to_thread(make_preview_lottie, lottie_obj)
        item_raw = await asyncio.to_thread(json.dumps, lottie_obj, separators=(",", ":"))
        prev_raw = await asyncio.to_thread(json.dumps, preview_obj, separators=(",", ":"))

    async with catalog_lock:
        def _write_sync() -> None:
            items_dir = settings.items_dir
            previews_dir = settings.previews_dir
            items_dir.mkdir(parents=True, exist_ok=True)
            previews_dir.mkdir(parents=True, exist_ok=True)

            item_path = (items_dir / f"{item_id}.json").resolve()
            prev_path = (previews_dir / f"{item_id}.json").resolve()
            if item_path.parent != items_dir.resolve() or prev_path.parent != previews_dir.resolve():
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
    if file_id and settings.supabase_enabled:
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
        for folder in (settings.items_dir, settings.previews_dir):
            p = (folder / f"{item_id}.json").resolve()
            if p.parent == folder.resolve() and p.exists():
                p.unlink()
    if settings.supabase_enabled:
        try:
            await sb_delete_template(item_id)
            removed = True
        except Exception as e:
            logger.warning("Supabase delete template error: %s", scrub(str(e)))
    return removed


async def ensure_template_cached(item_id: str, row_hint: dict | None = None) -> Path | None:
    if not ITEM_ID_RE.match(item_id):
        return None
    item_path = (settings.items_dir / f"{item_id}.json").resolve()
    prev_path = (settings.previews_dir / f"{item_id}.json").resolve()
    if item_path.is_file() and prev_path.is_file():
        return item_path

    lock = _get_hydrate_lock(item_id)
    try:
        async with lock:
            if item_path.is_file() and prev_path.is_file():
                return item_path

            if item_path.is_file() and not prev_path.is_file():
                def _regen_preview() -> None:
                    settings.previews_dir.mkdir(parents=True, exist_ok=True)
                    orig_data = json.loads(item_path.read_text("utf-8"))
                    prev_data = make_preview_lottie(orig_data)
                    tmp_prev = prev_path.with_suffix(".tmp")
                    tmp_prev.write_text(json.dumps(prev_data, separators=(",", ":")), "utf-8")
                    os.replace(tmp_prev, prev_path)

                async with lottie_cpu_sem:
                    await asyncio.to_thread(_regen_preview)
                return item_path

            if not settings.supabase_enabled:
                return None

            row = row_hint or await sb_get_template(item_id)
            if not row or not row.get("file_id"):
                return None

            file_info = await telegram_client.tg_retry("getFile", json={"file_id": row["file_id"]})
            raw = await telegram_client.download_tg_file(file_info["file_path"])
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
                logger.warning("Hydrate skip %s: %s", row.get("id"), scrub(str(e)))

    await asyncio.gather(*(worker(r) for r in rows), return_exceptions=True)


async def restore_catalog_from_supabase() -> list[dict]:
    global hydrate_task
    if not settings.supabase_enabled:
        return read_index()
    try:
        rows = await sb_list_templates()
    except Exception as e:
        logger.warning("Supabase list templates error: %s", scrub(str(e)))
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
        and not ((settings.items_dir / f"{r['id']}.json").is_file() and (settings.previews_dir / f"{r['id']}.json").is_file())
    ]
    if missing and (not hydrate_task or hydrate_task.done()):
        hydrate_task = asyncio.create_task(hydrate_missing_files_from_supabase(missing))
    return items


def seed_initial_cache() -> None:
    if read_index() or not settings.seed_dir.is_dir():
        return
    settings.items_dir.mkdir(parents=True, exist_ok=True)
    settings.previews_dir.mkdir(parents=True, exist_ok=True)
    items = []
    for p in sorted(settings.seed_dir.iterdir()):
        if p.suffix.lower() not in {".json", ".tgs", ".lottie"} or not p.is_file():
            continue
        try:
            lottie_obj = unpack_to_lottie_json(p.read_bytes(), p.name)
            item_id = "seed_" + re.sub(r"[^a-zA-Z0-9_-]", "_", p.stem)[:48]
            (settings.items_dir / f"{item_id}.json").write_text(json.dumps(lottie_obj, separators=(",", ":")), "utf-8")
            (settings.previews_dir / f"{item_id}.json").write_text(
                json.dumps(make_preview_lottie(lottie_obj), separators=(",", ":")), "utf-8"
            )
            items.append({
                "id": item_id,
                "name": p.name,
                "category": "",
                "w": lottie_obj.get("w", 512),
                "h": lottie_obj.get("h", 512),
                "updatedAt": int(time.time()),
            })
        except Exception as e:
            logger.warning("Seed skip %s: %s", p.name, scrub(str(e)))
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
        file_info = await telegram_client.tg_retry("getFile", json={"file_id": doc["file_id"]})
        raw = await telegram_client.download_tg_file(file_info["file_path"])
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
        file_info = await telegram_client.tg_retry("getFile", json={"file_id": sticker["file_id"]})
        raw = await telegram_client.download_tg_file(file_info["file_path"])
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
        probe = await telegram_client.tg_retry(
            "sendMessage",
            json={"chat_id": channel_ref, "text": ".", "disable_notification": True},
        )
        mid = int(probe["message_id"])
        mark_ignored_channel_msg(mid)
        try:
            await telegram_client.tg_retry("deleteMessage", json={"chat_id": channel_ref, "message_id": mid})
        except Exception as e:
            logger.warning("Probe delete warning: %s", scrub(str(e)))
        return max(0, mid - 1), True
    except Exception as e:
        logger.warning("Channel max_id probe fallback: %s", scrub(str(e)))
        return 120, False


async def sync_channel_history(force: bool = False) -> int:
    global last_sync_ts
    if not settings.channel_id:
        return 0

    async with sync_lock:
        now = time.monotonic()
        if not force and settings.index_file.exists() and read_index():
            return len(read_index())
        if not force and (now - last_sync_ts) < 5.0 and settings.index_file.exists():
            return len(read_index())
        last_sync_ts = now

        if settings.supabase_enabled and not force:
            restored = await restore_catalog_from_supabase()
            if restored:
                return len(restored)

        chat = await resolve_channel()
        channel_ref = resolved_channel_id or settings.channel_id
        existing_ids: set[str] = set()
        existing_mids: set[int] = set()
        for x in read_index():
            if x.get("id"):
                existing_ids.add(x["id"])
            if isinstance(x.get("messageId"), int):
                existing_mids.add(x["messageId"])

        if settings.supabase_enabled:
            try:
                sb_rows = await sb_list_templates()
                for r in sb_rows:
                    if r.get("id"):
                        existing_ids.add(r["id"])
                    if isinstance(r.get("message_id"), int):
                        existing_mids.add(r["message_id"])
            except Exception as e:
                logger.warning("Sync Supabase list warning: %s", scrub(str(e)))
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
                    logger.warning("Pinned ingest error: %s", scrub(str(e)))

        max_id, exact = await probe_max_channel_message_id(channel_ref)
        if max_id <= 0:
            if not settings.index_file.exists():
                write_index_atomic(read_index())
            return added

        sinks: list[str] = []
        if settings.sync_chat_id:
            sinks.append(settings.sync_chat_id)
        for uid in sorted(settings.admin_ids):
            sinks.append(str(uid))
        sinks.append(channel_ref)

        sink_idx = 0
        id_iter = range(max_id, max(0, max_id - settings.max_sync_messages), -1) if exact else range(1, max_id + 1)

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
                    fwd = await telegram_client.tg_retry(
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
                    logger.warning("Sync forward warning: %s", scrub(str(e)))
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
                    logger.warning("Sync ingest %s error: %s", item_id, scrub(str(e)))
                finally:
                    try:
                        await telegram_client.tg_retry(
                            "deleteMessage", json={"chat_id": sinks[sink_idx], "message_id": fwd["message_id"]}
                        )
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

        if not settings.index_file.exists():
            write_index_atomic(read_index())
        logger.info("Channel sync finished: added=%s, total=%s", added, len(read_index()))
        return added


def start_background_sync(force: bool = False) -> asyncio.Task | None:
    global sync_task
    if not settings.channel_id:
        return None
    if sync_task and not sync_task.done():
        return sync_task
    sync_task = asyncio.create_task(sync_channel_history(force=force))
    return sync_task
