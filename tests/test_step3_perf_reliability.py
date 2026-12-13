import asyncio
import hashlib
import hmac
import json
import os
import time
from urllib.parse import urlencode

import pytest
from httpx import ASGITransport, AsyncClient

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN_SECRET")
os.environ.setdefault("PROXY_SECRET", "super_proxy_secret_value")

import main  # noqa: E402
from app import billing, bot_handlers, catalog_sync, config, models, security, telegram_client  # noqa: E402


def make_init_data(user_id: int = 42, token: str = "123456:TEST_TOKEN_SECRET") -> str:
    params = {
        "auth_date": str(int(time.time())),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": user_id, "first_name": "Test"}, separators=(",", ":")),
    }
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    params["hash"] = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    return urlencode(params)


@pytest.mark.asyncio
async def test_polling_dispatches_pre_checkout_without_blocking_on_slow_ingest(monkeypatch):
    answered_at = None
    ingest_started = asyncio.Event()
    release_ingest = asyncio.Event()

    async def slow_ingest(msg, fallback_id):
        ingest_started.set()
        await release_ingest.wait()
        return fallback_id

    async def fast_check(*args, **kwargs):
        return True

    async def fake_tg(method, **kwargs):
        nonlocal answered_at
        if method == "answerPreCheckoutQuery":
            answered_at = time.monotonic()
        return True

    monkeypatch.setattr(config.settings, "channel_id", "-100123")
    monkeypatch.setattr(catalog_sync, "resolved_channel_id", "-100123")
    monkeypatch.setattr(catalog_sync, "ingest_message", slow_ingest)
    monkeypatch.setattr(billing, "db_check_pre_checkout", fast_check)
    monkeypatch.setattr(telegram_client, "tg", fake_tg)

    updates = [
        {
            "update_id": 1,
            "channel_post": {"message_id": 10, "chat": {"id": -100123}, "document": {"file_id": "f1"}},
        },
        {
            "update_id": 2,
            "pre_checkout_query": {
                "id": "pq_fast",
                "from": {"id": 99},
                "invoice_payload": "stixy:99:1",
                "currency": "XTR",
                "total_amount": 25,
            },
        },
    ]

    t0 = time.monotonic()
    tasks = set()
    sem = asyncio.Semaphore(4)
    offset = bot_handlers.dispatch_updates_batch(updates, sem, tasks)
    assert offset == 3
    await asyncio.sleep(0.05)
    assert answered_at is not None, "pre_checkout_query was blocked by slow channel_post"
    assert (answered_at - t0) < 0.25
    release_ingest.set()
    await asyncio.gather(*tasks, return_exceptions=True)


@pytest.mark.asyncio
async def test_polling_handles_409_with_exponential_backoff(monkeypatch):
    sleep_calls = []
    attempts = 0

    async def fake_tg(method, **kwargs):
        nonlocal attempts
        if method in {"deleteWebhook", "resolve_channel", "setChatMenuButton"}:
            return True
        if method == "getUpdates":
            attempts += 1
            if attempts <= 3:
                raise models.TelegramAPIError("Conflict: terminated by other getUpdates request", error_code=409)
            raise asyncio.CancelledError()
        return True

    async def fake_sleep(delay):
        sleep_calls.append(delay)

    async def fake_resolve():
        return None

    async def fake_restore():
        return []

    monkeypatch.setattr(telegram_client, "tg", fake_tg)
    monkeypatch.setattr(catalog_sync, "resolve_channel", fake_resolve)
    monkeypatch.setattr(catalog_sync, "restore_catalog_from_supabase", fake_restore)
    monkeypatch.setattr(bot_handlers.asyncio, "sleep", fake_sleep)

    await bot_handlers.polling_loop()
    assert sleep_calls == [2.0, 4.0, 8.0]


@pytest.mark.asyncio
async def test_sticker_set_offloads_lottie_build_to_thread(tmp_path, monkeypatch):
    orig = tmp_path / "item_1.json"
    orig.write_text(json.dumps({"v": "5.7.4", "w": 512, "h": 512, "layers": []}), "utf-8")

    class FakeRepo:
        async def reserve_pack_credit(self, uid, sn, title, pt, *, now=None):
            return {"ok": True, "is_paid": True, "reservation_id": None, "credits": 0, "conflict": False}

        async def get_user_state(self, uid):
            return 0, []

    to_thread_calls = []
    real_to_thread = asyncio.to_thread

    async def spy_to_thread(func, /, *args, **kwargs):
        to_thread_calls.append(getattr(func, "__name__", str(func)))
        return await real_to_thread(func, *args, **kwargs)

    async def fake_ensure(item_id, row_hint=None):
        return orig

    async def fake_bot_username():
        return "stixy_test_bot"

    async def fake_tg(method, **kwargs):
        return True

    monkeypatch.setattr(billing, "billing_repo", FakeRepo())
    monkeypatch.setattr(catalog_sync, "ensure_template_cached", fake_ensure)
    monkeypatch.setattr(telegram_client, "get_bot_username", fake_bot_username)
    monkeypatch.setattr(telegram_client, "tg", fake_tg)
    monkeypatch.setattr(asyncio, "to_thread", spy_to_thread)

    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        r = await client.post(
            "/api/sticker-set",
            headers={"X-Telegram-Init-Data": make_init_data(user_id=77)},
            json={"itemId": "item_1", "packName": "thread_pack"},
        )
    assert r.status_code == 200
    assert r.json()["ok"] is True
    assert "build_tgs_bytes_sync" in to_thread_calls


def test_rate_buckets_cleanup_and_disk_cache_prune(tmp_path, monkeypatch):
    security.rate_buckets.clear()
    security.rate_buckets["old:1"].append(time.monotonic() - 120.0)
    security.check_rate_limit("cur:2", limit=10, window_sec=60)
    security.prune_rate_buckets(window_sec=60)
    assert "old:1" not in security.rate_buckets
    assert "cur:2" in security.rate_buckets

    items_dir = tmp_path / "items"
    previews_dir = tmp_path / "previews_v2"
    items_dir.mkdir()
    previews_dir.mkdir()
    monkeypatch.setattr(config.settings, "cache_dir", tmp_path)

    for i, mtime in enumerate([100, 200, 300]):
        p1 = items_dir / f"id_{i}.json"
        p2 = previews_dir / f"id_{i}.json"
        p1.write_bytes(b"x" * 100)
        p2.write_bytes(b"y" * 50)
        os.utime(p1, (mtime, mtime))
        os.utime(p2, (mtime, mtime))

    catalog_sync.prune_disk_cache(max_bytes=320)
    assert not (items_dir / "id_0.json").exists()
    assert (items_dir / "id_1.json").exists()
    assert (items_dir / "id_2.json").exists()


@pytest.mark.asyncio
async def test_api_catalog_does_not_block_on_sync(tmp_path, monkeypatch):
    monkeypatch.setattr(config.settings, "cache_dir", tmp_path)
    monkeypatch.setattr(config.settings, "supabase_url", "")
    monkeypatch.setattr(config.settings, "supabase_key", "")
    monkeypatch.setattr(config.settings, "channel_id", "-100123")

    sync_release = asyncio.Event()

    async def slow_sync():
        await sync_release.wait()
        return 0

    task = asyncio.create_task(slow_sync())
    monkeypatch.setattr(catalog_sync, "sync_task", task)

    t0 = time.monotonic()
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        r = await client.get("/api/catalog", headers={"X-Telegram-Init-Data": make_init_data(user_id=88)})
    elapsed = time.monotonic() - t0
    sync_release.set()
    await task

    assert r.status_code == 200
    assert r.json()["syncing"] is True
    assert elapsed < 0.5
