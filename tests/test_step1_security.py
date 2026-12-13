import gzip
import hashlib
import hmac
import io
import json
import os
import time
import zipfile
from urllib.parse import urlencode

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

os.environ.setdefault("BOT_TOKEN", "123456:TEST_TOKEN_SECRET")
os.environ.setdefault("PROXY_SECRET", "super_proxy_secret_value")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("SUPABASE_SECRET_KEY", "sb_secret_test_key")

import main  # noqa: E402
from app import billing, bot_handlers, catalog_sync, config, lottie_engine, models, security, telegram_client  # noqa: E402


def make_init_data(user_id: int = 42, auth_date: int | None = None, token: str = "123456:TEST_TOKEN_SECRET", tamper: bool = False) -> str:
    if auth_date is None:
        auth_date = int(time.time())
    params = {
        "auth_date": str(auth_date),
        "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
        "user": json.dumps({"id": user_id, "first_name": "Test"}, separators=(",", ":")),
    }
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(params.items()))
    secret_key = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
    h = hmac.new(secret_key, check_string.encode(), hashlib.sha256).hexdigest()
    if tamper:
        h = "0" * 64
    params["hash"] = h
    return urlencode(params)


def test_static_exposure_blocked():
    client = TestClient(main.app, raise_server_exceptions=False)
    assert client.get("/").status_code == 200
    assert client.get("/js/app.js").status_code == 200
    assert client.get("/styles/style.css").status_code == 200
    assert client.get("/styles/logo.svg").status_code == 200

    for forbidden in [
        "/main.py",
        "/requirements.txt",
        "/Dockerfile",
        "/.git/HEAD",
        "/.git/config",
        "/cache/stixy.db",
        "/cache/index.json",
        "/styles/../../main.py",
        "/js/../main.py",
    ]:
        r = client.get(forbidden)
        assert r.status_code == 404, f"Expected 404 for {forbidden}, got {r.status_code}"


def test_default_cache_dir_outside_base_dir():
    assert config.BASE_DIR not in config.settings.cache_dir.parents and config.settings.cache_dir != config.BASE_DIR


def test_verify_init_data_cases(monkeypatch):
    valid = make_init_data(user_id=101)
    user = security.verify_init_data(valid)
    assert user["id"] == 101

    expired = make_init_data(user_id=101, auth_date=int(time.time()) - config.settings.init_data_ttl_sec - 10)
    with pytest.raises(HTTPException) as exc:
        security.verify_init_data(expired)
    assert exc.value.status_code == 401

    future = make_init_data(user_id=101, auth_date=int(time.time()) + 120)
    with pytest.raises(HTTPException) as exc:
        security.verify_init_data(future)
    assert exc.value.status_code == 401

    tampered = make_init_data(user_id=101, tamper=True)
    with pytest.raises(HTTPException) as exc:
        security.verify_init_data(tampered)
    assert exc.value.status_code == 401

    monkeypatch.setattr(config.settings, "allowed_user_ids", {999})
    with pytest.raises(HTTPException) as exc:
        security.verify_init_data(valid)
    assert exc.value.status_code == 403


def test_unpack_to_lottie_json_and_bombs():
    sample = {"v": "5.7.4", "layers": []}
    raw_json = json.dumps(sample).encode("utf-8")
    assert lottie_engine.unpack_to_lottie_json(raw_json, "a.json") == sample
    assert lottie_engine.unpack_to_lottie_json(gzip.compress(raw_json), "a.tgs") == sample

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("manifest.json", json.dumps({"animations": [{"id": "x"}]}))
        zf.writestr("animations/x.json", raw_json)
    assert lottie_engine.unpack_to_lottie_json(buf.getvalue(), "a.lottie") == sample

    bomb_gz = gzip.compress(b'{"layers":[]}' + b" " * (config.MAX_CHANNEL_UNPACKED_BYTES + 100))
    with pytest.raises(ValueError):
        lottie_engine.unpack_to_lottie_json(bomb_gz, "bomb.tgs")

    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("anim.json", b'{"layers":[]}' + b" " * (config.MAX_CHANNEL_UNPACKED_BYTES + 100))
    with pytest.raises(ValueError):
        lottie_engine.unpack_to_lottie_json(zbuf.getvalue(), "bomb.lottie")

    deep = b"[" * 1500 + b"]" * 1500
    with pytest.raises(ValueError):
        lottie_engine.unpack_to_lottie_json(deep, "deep.json")


@pytest.mark.asyncio
async def test_admin_zip_rejects_zip_bomb(monkeypatch):
    zbuf = io.BytesIO()
    with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("huge.json", b'{"layers":[]}' + b" " * (config.MAX_CHANNEL_UNPACKED_BYTES + 1024))
    raw_zip = zbuf.getvalue()
    assert len(raw_zip) < config.MAX_CHANNEL_FILE_BYTES

    async def fake_tg_retry(method, **kwargs):
        return {"file_path": "docs/huge.zip"}

    async def fake_download(file_path, max_bytes=None):
        return raw_zip

    monkeypatch.setattr(telegram_client, "tg_retry", fake_tg_retry)
    monkeypatch.setattr(telegram_client, "download_tg_file", fake_download)

    sess = {"id": "s1", "items": [], "prompt_msg_id": None, "timer_task": None}
    msg = {"document": {"file_id": "f1", "file_name": "pack.zip", "file_size": len(raw_zip)}}
    with pytest.raises(ValueError):
        await bot_handlers._collect_admin_message_into_session(msg, sess)


def test_sticker_set_request_rejects_nan_and_oversized_fields():
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        models.StickerSetRequest.model_validate({
            "itemId": "../etc/passwd",
            "packName": "valid_pack",
        })

    with pytest.raises(ValidationError):
        models.StickerSetRequest.model_validate({
            "itemId": "tmpl_1",
            "packName": "valid_pack",
            "rawBounds": [0.0, float("nan"), 100.0, 10.0],
        })

    with pytest.raises(ValidationError):
        models.StickerSetRequest.model_validate({
            "itemId": "tmpl_1",
            "packName": "valid_pack",
            "rawGlyphs": [{"c": True, "v": [[0.0, 1.0, 2.0, 3.0]], "i": [[0.0, 0.0]], "o": [[0.0, 0.0]]}],
        })

    with pytest.raises(ValidationError):
        models.StickerSetRequest.model_validate({
            "itemId": "tmpl_1",
            "packName": "valid_pack",
            "colorMap": {f"#00{i:04X}": "#FFFFFF" for i in range(100)},
        })

    with pytest.raises(ValidationError):
        models.StickerSetRequest.model_validate({
            "itemId": "tmpl_1",
            "packName": "valid_pack",
            "packType": "invalid_type",
        })


def test_scrub_redacts_all_secrets():
    text = (
        f"tok={config.settings.bot_token} key={config.settings.supabase_key} "
        f"px={config.settings.proxy_secret} sb={config.settings.supabase_url}"
    )
    scrubbed = config.scrub(text)
    assert config.settings.bot_token not in scrubbed
    assert config.settings.supabase_key not in scrubbed
    assert config.settings.proxy_secret not in scrubbed


def test_sticker_set_does_not_leak_internal_error(monkeypatch, tmp_path):
    orig = tmp_path / "item_1.json"
    orig.write_text(json.dumps({"v": "5.7.4", "w": 512, "h": 512, "layers": []}), "utf-8")

    async def fake_ensure(item_id, row_hint=None):
        return orig

    async def fake_bot_username():
        return "stixy_test_bot"

    class FakeRepo:
        async def reserve_pack_credit(self, uid, sn, title, pt, *, now=None):
            return {"ok": False, "is_paid": False, "reservation_id": None, "credits": 0, "conflict": False}

        async def get_user_state(self, uid):
            return 0, []

    async def fake_invoice_link(uid, title):
        raise RuntimeError("Supabase 500: internal_secret_stack_detail")

    monkeypatch.setattr(catalog_sync, "ensure_template_cached", fake_ensure)
    monkeypatch.setattr(telegram_client, "get_bot_username", fake_bot_username)
    monkeypatch.setattr(billing, "billing_repo", FakeRepo())
    monkeypatch.setattr(billing, "create_stars_invoice_link", fake_invoice_link)

    client = TestClient(main.app, raise_server_exceptions=False)
    r = client.post(
        "/api/sticker-set",
        headers={"X-Telegram-Init-Data": make_init_data(user_id=55)},
        json={"itemId": "item_1", "packName": "my_test_pack"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is False
    assert "internal_secret_stack_detail" not in body["error"]
    assert "Supabase" not in body["error"]
