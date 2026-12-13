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
from app import billing, bot_handlers, catalog_sync, config, models, telegram_client  # noqa: E402
from app.repositories import sqlite as sqlite_repo  # noqa: E402
from app.repositories import supabase as supabase_repo  # noqa: E402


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


@pytest.fixture
def isolated_sqlite(tmp_path, monkeypatch):
    db_path = tmp_path / "test_billing.db"
    items_dir = tmp_path / "items"
    items_dir.mkdir()
    orig_item = items_dir / "item_1.json"
    orig_item.write_text(json.dumps({"v": "5.7.4", "w": 512, "h": 512, "layers": []}), "utf-8")

    monkeypatch.setattr(config.settings, "supabase_url", "")
    monkeypatch.setattr(config.settings, "supabase_key", "")
    monkeypatch.setattr(config.settings, "cache_dir", tmp_path)
    monkeypatch.setattr(config.settings, "allow_sqlite_fallback", True)
    monkeypatch.setattr(billing, "billing_repo", sqlite_repo.SqliteBillingRepo(db_path))
    sqlite_repo.init_db(db_path)

    async def fake_ensure(item_id, row_hint=None):
        return orig_item

    async def fake_bot_username():
        return "stixy_test_bot"

    monkeypatch.setattr(catalog_sync, "ensure_template_cached", fake_ensure)
    monkeypatch.setattr(telegram_client, "get_bot_username", fake_bot_username)
    return db_path


@pytest.mark.asyncio
async def test_parallel_sticker_set_with_one_credit_creates_only_one_pack(isolated_sqlite, monkeypatch):
    uid = 7001
    await billing.db_grant_credits(uid, 1)

    tg_calls = []

    async def fake_tg(method, **kwargs):
        tg_calls.append(method)
        if method == "getStickerSet":
            raise models.TelegramAPIError("Bad Request: STICKERSET_INVALID", error_code=400)
        if method == "createNewStickerSet":
            await asyncio.sleep(0.08)
            return True
        if method == "createInvoiceLink":
            return "https://t.me/$fake_invoice"
        return True

    monkeypatch.setattr(telegram_client, "tg", fake_tg)

    headers = {"X-Telegram-Init-Data": make_init_data(user_id=uid)}
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        r1, r2 = await asyncio.gather(
            client.post("/api/sticker-set", headers=headers, json={"itemId": "item_1", "packName": "pack_alpha"}),
            client.post("/api/sticker-set", headers=headers, json={"itemId": "item_1", "packName": "pack_beta"}),
        )

    b1, b2 = r1.json(), r2.json()
    successes = [b for b in (b1, b2) if b.get("ok") is True]
    assert len(successes) == 1, f"Expected exactly 1 pack created, got: {b1}, {b2}"
    assert tg_calls.count("createNewStickerSet") == 1
    credits, packs = await billing.db_get_user_state(uid)
    assert credits == 0
    assert len(packs) == 1


@pytest.mark.asyncio
async def test_refund_checks_get_sticker_set_and_commits_if_created(isolated_sqlite, monkeypatch):
    uid = 7002
    await billing.db_grant_credits(uid, 1)

    async def fake_tg(method, **kwargs):
        if method == "getStickerSet":
            if not hasattr(fake_tg, "created"):
                raise models.TelegramAPIError("STICKERSET_INVALID", error_code=400)
            return {"name": "pack_timeout_by_stixy_test_bot", "stickers": [{"file_id": "x"}]}
        if method == "createNewStickerSet":
            fake_tg.created = True
            raise models.TelegramAPIError("Ошибка связи с Telegram API")
        return True

    monkeypatch.setattr(telegram_client, "tg", fake_tg)
    headers = {"X-Telegram-Init-Data": make_init_data(user_id=uid)}
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        r = await client.post("/api/sticker-set", headers=headers, json={"itemId": "item_1", "packName": "pack_timeout"})

    body = r.json()
    assert body["ok"] is True
    assert body["created"] is True
    credits, packs = await billing.db_get_user_state(uid)
    assert credits == 0
    assert len(packs) == 1


@pytest.mark.asyncio
async def test_refund_on_confirmed_absent_pack_is_idempotent(isolated_sqlite, monkeypatch):
    uid = 7003
    await billing.db_grant_credits(uid, 1)

    async def fake_tg(method, **kwargs):
        if method == "getStickerSet":
            raise models.TelegramAPIError("STICKERSET_INVALID", error_code=400)
        if method == "createNewStickerSet":
            raise models.TelegramAPIError("Ошибка связи с Telegram API")
        return True

    monkeypatch.setattr(telegram_client, "tg", fake_tg)
    headers = {"X-Telegram-Init-Data": make_init_data(user_id=uid)}
    async with AsyncClient(transport=ASGITransport(app=main.app), base_url="http://test") as client:
        r = await client.post("/api/sticker-set", headers=headers, json={"itemId": "item_1", "packName": "pack_fail"})

    body = r.json()
    assert body["ok"] is False
    credits, packs = await billing.db_get_user_state(uid)
    assert credits == 1
    assert packs == []

    repo = billing.billing_repo
    res = await repo.reserve_pack_credit(uid, "pack_x_by_stixy_test_bot", "T", "emoji")
    assert res["ok"] is True
    r1 = await repo.refund_pack_reservation(res["reservation_id"], uid)
    r2 = await repo.refund_pack_reservation(res["reservation_id"], uid)
    assert r1 is True
    assert r2 is False
    credits_after, _ = await billing.db_get_user_state(uid)
    assert credits_after == 1


@pytest.mark.asyncio
async def test_stale_reservation_reconciler_refunds_absent_and_commits_existing(isolated_sqlite, monkeypatch):
    uid = 7004
    await billing.db_grant_credits(uid, 2)
    repo = billing.billing_repo

    old_ts = int(time.time()) - 600
    res_absent = await repo.reserve_pack_credit(uid, "absent_pack_by_bot", "A", "emoji", now=old_ts)
    res_exists = await repo.reserve_pack_credit(uid, "exists_pack_by_bot", "B", "emoji", now=old_ts)
    assert res_absent["ok"] and res_exists["ok"]

    async def fake_tg(method, **kwargs):
        if method == "getStickerSet":
            name = (kwargs.get("json") or {}).get("name")
            if name == "exists_pack_by_bot":
                return {"name": name, "stickers": [{"file_id": "s1"}]}
            raise models.TelegramAPIError("STICKERSET_INVALID", error_code=400)
        return True

    monkeypatch.setattr(telegram_client, "tg", fake_tg)
    await billing.reconcile_stale_reservations(ttl_sec=120)

    credits, packs = await billing.db_get_user_state(uid)
    assert credits == 1
    assert [p["shortName"] for p in packs] == ["exists_pack_by_bot"]


@pytest.mark.asyncio
async def test_pre_checkout_always_answers_even_on_db_error(isolated_sqlite, monkeypatch):
    answered = []

    async def broken_check(*args, **kwargs):
        raise RuntimeError("Supabase connection timeout")

    async def fake_tg(method, **kwargs):
        if method == "answerPreCheckoutQuery":
            answered.append(kwargs.get("json"))
        return True

    monkeypatch.setattr(billing, "db_check_pre_checkout", broken_check)
    monkeypatch.setattr(telegram_client, "tg", fake_tg)

    await bot_handlers.handle_update({
        "pre_checkout_query": {
            "id": "pq_123",
            "from": {"id": 888},
            "invoice_payload": "stixy:888:abc",
            "currency": "XTR",
            "total_amount": 25,
        }
    })

    assert len(answered) == 1
    assert answered[0]["pre_checkout_query_id"] == "pq_123"
    assert answered[0]["ok"] is False
    assert answered[0]["error_message"]


@pytest.mark.asyncio
async def test_payment_flow_and_charge_id_idempotency(isolated_sqlite, monkeypatch):
    uid = 7005
    payload = "stixy:7005:pay1"
    await billing.db_create_invoice(payload, uid, 25)

    assert await billing.db_check_pre_checkout(payload, uid, "XTR", 25) is True
    assert await billing.db_check_pre_checkout(payload, uid, "USD", 25) is False
    assert await billing.db_check_pre_checkout(payload, uid + 1, "XTR", 25) is False
    assert await billing.db_check_pre_checkout(payload, uid, "XTR", 10) is False

    assert await billing.db_mark_invoice_paid(payload, uid, "XTR", 25, "chg_1") is True
    assert await billing.db_mark_invoice_paid(payload, uid, "XTR", 25, "chg_1") is False
    credits, _ = await billing.db_get_user_state(uid)
    assert credits == 1


@pytest.mark.asyncio
async def test_supabase_repo_uses_atomic_rpc(monkeypatch):
    calls = []

    async def fake_sb(method, path, *, prefer=None, json_body=None):
        calls.append((method, path, json_body))
        if path == "rpc/stixy_mark_invoice_paid":
            return True
        if path == "rpc/stixy_grant_credits":
            return 3
        if path == "rpc/stixy_reserve_pack_credit":
            return [{"ok": True, "is_paid": False, "reservation_id": "res-uuid-1", "credits": 2, "conflict": False}]
        if path == "rpc/stixy_refund_pack_reservation":
            return [{"refunded": True, "credits": 3}]
        return None

    monkeypatch.setattr(supabase_repo, "sb_request", fake_sb)
    repo = supabase_repo.SupabaseBillingRepo()
    assert await repo.mark_invoice_paid("p1", 10, "XTR", 25, "c1") is True
    assert await repo.grant_credits(10, 2) == 3
    res = await repo.reserve_pack_credit(10, "pack_by_bot", "T", "emoji")
    assert res["reservation_id"] == "res-uuid-1"
    assert await repo.refund_pack_reservation("res-uuid-1", 10) is True
    assert [c[1] for c in calls] == [
        "rpc/stixy_mark_invoice_paid",
        "rpc/stixy_grant_credits",
        "rpc/stixy_reserve_pack_credit",
        "rpc/stixy_refund_pack_reservation",
    ]


def test_anon_key_not_accepted_and_prod_fails_without_supabase(monkeypatch):
    monkeypatch.delenv("SUPABASE_SECRET_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_SERVICE_ROLE_KEY", raising=False)
    monkeypatch.delenv("SUPABASE_KEY", raising=False)
    monkeypatch.setenv("SUPABASE_ANON_KEY", "anon_jwt_should_not_be_used")
    assert config.resolve_supabase_key() == ""

    monkeypatch.setenv("SUPABASE_KEY", "sb_publishable_123")
    assert config.resolve_supabase_key() == ""

    monkeypatch.setattr(config.settings, "space_host", "stixy-test.hf.space")
    monkeypatch.setattr(config.settings, "supabase_url", "")
    monkeypatch.setattr(config.settings, "supabase_key", "")
    monkeypatch.setattr(config.settings, "allow_sqlite_fallback", False)
    with pytest.raises(RuntimeError):
        billing.validate_storage_config()
